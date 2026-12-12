"""Tests for secrets wiring in the bwrap builder.

The builder returns a command line (it never runs bwrap), so these tests
inspect the returned argument list rather than executing anything.

The secrets block is appended after the config mounts, so ``--dir /run/secrets``
always precedes the per-secret ``--ro-bind`` targets — the ordering bwrap
requires (a mount point must exist before anything under it is bind-mounted).
"""

import os
from pathlib import Path

import pytest

import agent_nook.sandbox.oci as oci_mod
from agent_nook.sandbox import secret as secret_mod

from agent_nook.config.config import Mount
from agent_nook.config.config import SandboxConfig
from agent_nook.sandbox.builder import BwrapBuilder
from agent_nook.sandbox.secret import SecretMount
from agent_nook.sandbox.secret import SecretsBundle

HOST_SECRET = "/tmp/agent-nook-secrets-abc/gh-token"
MANIFEST = "/tmp/agent-nook-secrets-abc/secrets.env"
WRAPPER = "/host/agent_nook/secrets_env.py"


def _has(cmd: list[str], block: list[str]) -> bool:
    """Whether ``block`` appears as a contiguous run inside ``cmd``."""
    return any(cmd[i : i + len(block)] == block for i in range(len(cmd) - len(block) + 1))


def _file_only_bundle() -> SecretsBundle:
    """A single file-only secret (no env exposure → no wrapper)."""
    return SecretsBundle(
        temp_dir="/tmp/agent-nook-secrets-abc",
        mounts=[SecretMount(name="gh-token", host_path=HOST_SECRET, target="/run/secrets/gh-token", env_var=None)],
        manifest_host_path=None,
        wrapper_host_path=None,
    )


def _env_bundle() -> SecretsBundle:
    """A single env-exposed secret (needs the wrapper to export it)."""
    return SecretsBundle(
        temp_dir="/tmp/agent-nook-secrets-abc",
        mounts=[SecretMount(name="gh-token", host_path=HOST_SECRET, target="/run/secrets/gh-token", env_var="GH_TOKEN")],
        manifest_host_path=MANIFEST,
        wrapper_host_path=WRAPPER,
    )


def _config(secrets_root: bool = False) -> SandboxConfig:
    """Minimal config; mounts ``/run/secrets`` itself when ``secrets_root``."""
    target = "/run/secrets" if secrets_root else "/run"
    return SandboxConfig(name="test", mounts=[Mount(target=target, type="tmpfs")])


def test_builder_no_secrets_by_default():
    """Without a secrets bundle, no /run/secrets wiring is added."""
    cmd = BwrapBuilder(_config()).build(["echo", "hi"])
    assert "/run/secrets" not in cmd
    assert "/run/secrets_env.py" not in cmd


def test_builder_file_only_secret_adds_ro_bind_and_dir():
    """A file-only secret is read-only bind-mounted into a created /run/secrets."""
    cmd = BwrapBuilder(_config()).build(["echo", "hi"], secrets=_file_only_bundle())

    assert _has(cmd, ["--dir", "/run/secrets"])
    assert _has(cmd, ["--ro-bind", HOST_SECRET, "/run/secrets/gh-token"])
    # No wrapper bits for a file-only secret.
    assert not _has(cmd, ["--ro-bind", MANIFEST, "/run/agent_nook_secrets.env"])
    assert not _has(cmd, ["--bind", WRAPPER, "/run/secrets_env.py"])


def test_builder_dir_before_ro_bind_targets():
    """The created /run/secrets dir precedes its per-secret read-only mounts."""
    cmd = BwrapBuilder(_config()).build(["echo", "hi"], secrets=_file_only_bundle())
    dir_idx = cmd.index("--dir")
    ro_bind_idx = cmd.index("--ro-bind")
    assert dir_idx < ro_bind_idx


def test_builder_env_secret_adds_wrapper_bits_and_prepends_wrapper(monkeypatch, tmp_path):
    """An env-exposed secret also binds the manifest + wrapper and prepends it.

    The wrapper runs via an interpreter the image provides, so this uses an
    ``oci`` root whose image exposes ``python3``.
    """
    mount = _oci_root(monkeypatch, tmp_path, python3=True)
    cmd = BwrapBuilder(SandboxConfig(name="test", mounts=[mount])).build(
        ["python3", "agent.py"], secrets=_env_bundle()
    )

    assert _has(cmd, ["--dir", "/run/secrets"])
    assert _has(cmd, ["--ro-bind", HOST_SECRET, "/run/secrets/gh-token"])
    assert _has(cmd, ["--ro-bind", MANIFEST, "/run/agent_nook_secrets.env"])
    assert _has(cmd, ["--bind", WRAPPER, "/run/secrets_env.py"])
    # The wrapper is prepended to the command (last args, appended after chdir).
    assert cmd[-4:] == ["python3", "/run/secrets_env.py", "python3", "agent.py"]


def test_builder_dir_skipped_when_secrets_root_already_mounted():
    """--dir /run/secrets is omitted when the config already mounts that path."""
    cmd = BwrapBuilder(_config(secrets_root=True)).build(["echo", "hi"], secrets=_file_only_bundle())

    assert "--tmpfs" in cmd and "/run/secrets" in cmd  # config mount
    assert not _has(cmd, ["--dir", "/run/secrets"])
    assert _has(cmd, ["--ro-bind", HOST_SECRET, "/run/secrets/gh-token"])


def test_builder_multiple_secrets_all_ro_bind(monkeypatch, tmp_path):
    """Every secret is read-only bind-mounted; the wrapper is prepended once.

    Env exposure needs an interpreter, so this uses an ``oci`` root whose image
    exposes ``python3``.
    """
    mount = _oci_root(monkeypatch, tmp_path, python3=True)
    bundle = SecretsBundle(
        temp_dir="/tmp/agent-nook-secrets-abc",
        mounts=[
            SecretMount(name="a", host_path="/tmp/agent-nook-secrets-abc/a", target="/run/secrets/a", env_var=None),
            SecretMount(name="b", host_path="/tmp/agent-nook-secrets-abc/b", target="/run/secrets/b", env_var="B"),
        ],
        manifest_host_path=MANIFEST,
        wrapper_host_path=WRAPPER,
    )
    cmd = BwrapBuilder(SandboxConfig(name="test", mounts=[mount])).build(["echo", "hi"], secrets=bundle)

    assert _has(cmd, ["--ro-bind", "/tmp/agent-nook-secrets-abc/a", "/run/secrets/a"])
    assert _has(cmd, ["--ro-bind", "/tmp/agent-nook-secrets-abc/b", "/run/secrets/b"])
    assert _has(cmd, ["--ro-bind", MANIFEST, "/run/agent_nook_secrets.env"])
    assert cmd[-4:] == ["python3", "/run/secrets_env.py", "echo", "hi"]


def test_builder_host_root_uses_py_wrapper(monkeypatch):
    """A non-OCI (host filesystem) root runs the Python wrapper via host python3.

    There is no image to inspect here — the root is the host filesystem
    (``ro-bind / /``), the default sandbox root — so we keep the long-standing
    contract of running the Python wrapper via the host's own ``python3``.
    """
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[Mount(source="/", target="/", type="ro-bind")])).build(
        ["python3", "agent.py"], secrets=_env_bundle()
    )
    assert _has(cmd, ["--bind", WRAPPER, "/run/secrets_env.py"])
    assert not _has(cmd, ["--bind", WRAPPER_SH, "/run/secrets_env.sh"])
    assert cmd[-4:] == ["python3", "/run/secrets_env.py", "python3", "agent.py"]


# ── OCI-root interpreter selection for the secrets wrapper ──────────────────
#
# The builder picks the wrapper from the *image's* own root (python3 if present,
# else a POSIX shell): it reads ``resolved_interpreter``, which ``Mount.build``
# sets during materialization. These tests stub ``materialize`` to publish a
# tiny fake rootfs under ``tmp_path`` with the requested interpreter
# executable(s), so ``resolve_interpreter`` reports exactly what the builder
# sees — no network or real image involved.

_WRAPPER_PY = secret_mod._secrets_env_host_path()
WRAPPER_SH = secret_mod._secrets_env_sh_host_path()


def _fake_interpreter(root: Path, rel: str) -> None:
    """Create ``root/rel`` as a 1-byte executable file (a fake interpreter)."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#x\n")
    os.chmod(path, 0o755)


def _oci_root(monkeypatch, tmp_path, *, python3=False, sh=False, sh_in_merged_bin=False):
    """An ``oci`` mount whose materialized root has the requested interpreter.

    ``materialize`` is stubbed to publish ``tmp_path/lower`` with the requested
    interpreter executable(s); ``resolve_interpreter`` then reports exactly what
    the builder sees. ``python3=True`` and ``sh=True`` may be combined (python3
    always wins); ``sh_in_merged_bin`` places ``sh`` under a merged ``/bin``.
    """
    lower = tmp_path / "lower"
    lower.mkdir(exist_ok=True)
    if python3:
        _fake_interpreter(lower, "usr/bin/python3")
    if sh:
        _fake_interpreter(lower, "bin/sh" if sh_in_merged_bin else "usr/bin/sh")
    monkeypatch.setattr(
        oci_mod,
        "materialize",
        lambda mount, reset=None, quiet=True: (str(lower), str(lower / "u"), str(lower / "w"), str(lower)),
    )
    return Mount(type="oci", image="docker://alpine:3.19")


def _oci_env_bundle(tmp_path):
    """An env-exposed secret with the real bundled wrapper paths set."""
    return SecretsBundle(
        temp_dir=str(tmp_path),
        mounts=[SecretMount(name="gh-token", host_path=HOST_SECRET, target="/run/secrets/gh-token", env_var="GH_TOKEN")],
        manifest_host_path=str(tmp_path / "secrets.env"),
        wrapper_host_path=_WRAPPER_PY,
        shell_wrapper_host_path=WRAPPER_SH,
    )


def test_builder_oci_python3_root_uses_py_wrapper(monkeypatch, tmp_path):
    """A python3 in the image root selects the Python wrapper."""
    mount = _oci_root(monkeypatch, tmp_path, python3=True)
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(
        ["python3", "agent.py"], secrets=_oci_env_bundle(tmp_path)
    )
    assert _has(cmd, ["--ro-bind", HOST_SECRET, "/run/secrets/gh-token"])
    assert _has(cmd, ["--ro-bind", str(tmp_path / "secrets.env"), "/run/agent_nook_secrets.env"])
    assert _has(cmd, ["--bind", _WRAPPER_PY, "/run/secrets_env.py"])
    assert not _has(cmd, ["--bind", WRAPPER_SH, "/run/secrets_env.sh"])
    assert cmd[-4:] == ["python3", "/run/secrets_env.py", "python3", "agent.py"]


def test_builder_oci_sh_root_uses_sh_wrapper(monkeypatch, tmp_path):
    """An image with only sh falls back to the POSIX-shell wrapper."""
    mount = _oci_root(monkeypatch, tmp_path, sh=True)
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(
        ["python3", "agent.py"], secrets=_oci_env_bundle(tmp_path)
    )
    assert _has(cmd, ["--ro-bind", str(tmp_path / "secrets.env"), "/run/agent_nook_secrets.env"])
    assert _has(cmd, ["--bind", WRAPPER_SH, "/run/secrets_env.sh"])
    assert not _has(cmd, ["--bind", _WRAPPER_PY, "/run/secrets_env.py"])
    assert cmd[-4:] == ["sh", "/run/secrets_env.sh", "python3", "agent.py"]


def test_builder_oci_python3_prefers_over_sh(monkeypatch, tmp_path):
    """When both python3 and sh exist, python3 is selected."""
    mount = _oci_root(monkeypatch, tmp_path, python3=True, sh=True)
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(
        ["python3", "agent.py"], secrets=_oci_env_bundle(tmp_path)
    )
    assert _has(cmd, ["--bind", _WRAPPER_PY, "/run/secrets_env.py"])
    assert not _has(cmd, ["--bind", WRAPPER_SH, "/run/secrets_env.sh"])
    assert cmd[-4:] == ["python3", "/run/secrets_env.py", "python3", "agent.py"]


def test_builder_oci_sh_in_merged_bin_dir(monkeypatch, tmp_path):
    """sh under a merged /bin (usrmerge image) is still detected as the wrapper."""
    mount = _oci_root(monkeypatch, tmp_path, sh=True, sh_in_merged_bin=True)
    cmd = BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(
        ["python3", "agent.py"], secrets=_oci_env_bundle(tmp_path)
    )
    assert _has(cmd, ["--bind", WRAPPER_SH, "/run/secrets_env.sh"])
    assert cmd[-4:] == ["sh", "/run/secrets_env.sh", "python3", "agent.py"]


def test_builder_oci_no_interpreter_raises(monkeypatch, tmp_path):
    """No python3 or sh in the image → the builder raises a clear error."""
    mount = _oci_root(monkeypatch, tmp_path)  # empty root: no interpreter
    with pytest.raises(RuntimeError, match="neither a python3 nor a POSIX shell"):
        BwrapBuilder(SandboxConfig(name="t", mounts=[mount])).build(
            ["python3", "agent.py"], secrets=_oci_env_bundle(tmp_path)
        )
