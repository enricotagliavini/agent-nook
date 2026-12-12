"""Tests for ConfigLoader."""

import argparse
import os

import pytest

from agent_nook.config.config import OCI_USER_UNRESOLVED
from agent_nook.config.config import SandboxConfig
from agent_nook.config.loader import ConfigLoader
from agent_nook.config.loader import ConfigValidationError


def test_load_yaml_basic():
    """Test loading a basic config."""
    loader = ConfigLoader()
    data = {
        "name": "test-sandbox",
        "chdir": "/tmp",
        "mounts": [
            {"target": "/proc", "type": "proc"},
            {"target": "/dev", "type": "dev"},
            {"target": "/tmp", "type": "tmpfs", "size": "100M"},
            {"source": "/host", "target": "/sandbox", "type": "bind"},
        ],
        "capabilities": {"drop": ["ALL"]},
        "unshare": {"pid": True, "uts": True, "user": True},
        "die_with_parent": True,
        "new_session": True,
    }
    config = loader.load_from_dict(data)

    assert config.name == "test-sandbox"
    assert config.chdir == "/tmp"
    assert len(config.mounts) == 5
    assert config.mounts[0].type == "proc"
    assert config.mounts[1].type == "dev"
    assert config.mounts[2].type == "tmpfs"
    assert config.mounts[2].size == "100M"
    assert config.mounts[2]._parse_size(config.mounts[2].size) == 104857600
    assert config.mounts[4].type == "tmpfs" and config.mounts[4].target == "/run"


def test_load_yaml_list_of_mounts():
    """Test loading config with list of mounts including tmpfs."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [
            {"target": "/proc", "type": "proc"},
            {"target": "/dev", "type": "dev"},
            {"target": "/home", "type": "tmpfs"},
            {"target": "/tmp", "type": "tmpfs", "size": "500M"},
            {"source": "/host/src", "target": "/app/src", "type": "bind"},
            {"source": "/host/ssl", "target": "/app/ssl", "type": "ro-bind"},
        ],
    }
    config = loader.load_from_dict(data)

    assert len(config.mounts) == 7
    assert config.mounts[0].type == "proc"
    assert config.mounts[1].type == "dev"
    assert config.mounts[2].type == "tmpfs"
    assert config.mounts[3].type == "tmpfs"
    assert config.mounts[3].size == "500M"
    assert config.mounts[4].type == "bind"
    assert config.mounts[5].type == "ro-bind"
    assert config.mounts[6].type == "tmpfs" and config.mounts[6].target == "/run"

    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [{"target": "/proc", "type": "proc"}],
        "env_vars": {"PATH": "/usr/bin", "MY_VAR": "value"},
    }
    config = loader.load_from_dict(data)

    assert config.env_vars == {"PATH": "/usr/bin", "MY_VAR": "value"}


def test_load_yaml_unset_vars():
    """Test loading config with unset_vars as comma-separated string."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [{"target": "/proc", "type": "proc"}],
        "unset_vars": "PATH HOME",
    }
    config = loader.load_from_dict(data)

    assert config.unset_vars == "PATH HOME"


def test_load_yaml_hostname():
    """Test loading config with hostname."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [{"target": "/proc", "type": "proc"}],
        "hostname": "myhost",
    }
    config = loader.load_from_dict(data)

    assert config.hostname == "myhost"


def test_load_yaml_override():
    """Test loading config without hostname results in None hostname.

    When hostname is not specified in the config dict, it defaults to None.
    """
    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [{"target": "/proc", "type": "proc"}],
    }
    config = loader.load_from_dict(data)
    assert config.hostname is None


def test_load_yaml_unknown_key_errors():
    """Test that unknown top-level keys raise ConfigValidationError."""
    loader = ConfigLoader()

    # Completely unknown key
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [{"target": "/proc", "type": "proc"}],
        "weird_key": "foo",
    }
    with pytest.raises(ConfigValidationError, match="unknown key 'weird_key'"):
        loader.load_from_dict(data)


def test_load_yaml_unknown_mount_type_errors():
    """Test that unknown mount types raise ConfigValidationError."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [
            {"target": "/proc", "type": "proc"},
            {"target": "/data", "type": "invalid-type"},
        ],
    }

    with pytest.raises(ConfigValidationError, match="unknown mount type 'invalid-type'"):
        loader.load_from_dict(data)


def test_load_from_dict_malformed_mount_entry_without_chdir_errors():
    """Test that non-dict mount entries are rejected even when chdir is absent.

    Regression test: _validate_structure() previously evaluated the mounts
    branch against a stale `value` left over from the previous field (chdir),
    so with chdir unset the mounts field was silently skipped and non-dict
    entries passed structure validation.
    """
    loader = ConfigLoader()

    # chdir absent — the case that was silently skipped before the fix
    data = {
        "name": "test",
        "mounts": ["not-a-dict"],
    }
    with pytest.raises(ConfigValidationError, match=r"mounts\[0\] must be a dict"):
        loader.load_from_dict(data)

    # chdir set — control case, validated before the fix as well
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": ["not-a-dict"],
    }
    with pytest.raises(ConfigValidationError, match=r"mounts\[0\] must be a dict"):
        loader.load_from_dict(data)


def test_load_from_dict():
    """Test that load_from_dict returns a SandboxConfig."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "chdir": "/tmp",
        "mounts": [
            {"target": "/proc", "type": "proc"},
            {"target": "/dev", "type": "dev"},
            {"target": "/tmp", "type": "tmpfs", "size": "100M"},
        ],
        "capabilities": {"drop": ["ALL"]},
    }

    config = loader.load_from_dict(data)
    assert isinstance(config, SandboxConfig)
    assert config.name == "test"
    assert len(config.mounts) == 4
    assert config.mounts[0].type == "proc"
    assert config.mounts[1].type == "dev"
    assert config.mounts[2].type == "tmpfs"
    assert config.mounts[3].type == "tmpfs" and config.mounts[3].target == "/run"
    assert config.capabilities.dropped == ["ALL"]


def test_load_from_dict_empty_mounts_errors():
    """Test that an empty mounts list raises ConfigValidationError."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [],
    }

    with pytest.raises(ConfigValidationError, match="at least one mount point"):
        loader.load_from_dict(data)


def _make_run_args(
    bind: list[str] | None = None,
    timeout: float | None = None,
    secrets: list[str] | None = None,
    secret_env: list[str] | None = None,
    oci_image: str | None = None,
    pull: str | None = None,
    uid: int | None = None,
    gid: int | None = None,
    cap_add: list[str] | None = None,
    cap_drop: list[str] | None = None,
) -> argparse.Namespace:
    """Build a minimal argparse.Namespace mimicking `agent-nook run` flags."""
    return argparse.Namespace(
        config=None,
        chdir=None,
        die_with_parent=True,
        new_session=True,
        hostname=None,
        timeout=timeout,
        bind=bind or [],
        ro_bind=[],
        cap_add=cap_add or [],
        cap_drop=cap_drop or [],
        unshare=[],
        env=[],
        unset_env=[],
        oci_image=oci_image,
        pull=pull,
        uid=uid,
        gid=gid,
        secret=secrets if secrets is not None else [],
        secret_env=secret_env if secret_env is not None else [],
    )


def test_load_with_overrides_timeout_cli_flag_overrides_config(tmp_path):
    """The --timeout CLI flag overrides the config file timeout."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\ntimeout: 60\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(_make_run_args([], timeout=5.5), path=str(config_file))

    assert config.timeout == 5.5


def test_load_with_overrides_no_timeout_flag_keeps_config(tmp_path):
    """Without --timeout, the config file timeout is unchanged."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\ntimeout: 60\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(_make_run_args([]), path=str(config_file))

    assert config.timeout == 60


def _cap_config_yaml() -> str:
    """Minimal runnable config with a capabilities block (drop ALL, keep none)."""
    return "name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\ncapabilities:\n  drop:\n    - ALL\n  keep: []\n"


def test_cli_cap_add_override_is_honored(tmp_path):
    """A --cap-add CLI flag lands in CapabilitySet.kept (regression: the
    override was silently dropped before the fix)."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(_cap_config_yaml(), encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args([], cap_add=["CAP_DAC_OVERRIDE"]), path=str(config_file))

    assert config.capabilities.kept == ["CAP_DAC_OVERRIDE"]
    assert config.capabilities.dropped == ["ALL"]
    assert config.capabilities.build() == ["--cap-drop", "ALL", "--cap-add", "CAP_DAC_OVERRIDE"]


def test_cli_cap_drop_append_to_config_drop(tmp_path):
    """A --cap-drop CLI flag is appended to the config-file drop list."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(_cap_config_yaml(), encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args([], cap_drop=["CAP_SYS_ADMIN"]), path=str(config_file))

    assert config.capabilities.dropped == ["ALL", "CAP_SYS_ADMIN"]


def test_cli_cap_add_without_capabilities_section(tmp_path):
    """--cap-add with no capabilities section in the config creates one."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args([], cap_add=["CAP_NET_BIND_SERVICE"]), path=str(config_file))

    assert config.capabilities.kept == ["CAP_NET_BIND_SERVICE"]
    assert config.capabilities.dropped == []


def test_load_from_dict_uid_gid():
    """uid / gid are parsed from the config into the dataclass as-is."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [{"target": "/run", "type": "tmpfs"}],
            "uid": 1000,
            "gid": 1001,
        }
    )
    assert config.uid == 1000
    assert config.gid == 1001


def test_load_from_dict_uid_gid_default_none():
    """uid / gid default to None when absent from the config."""
    config = ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/run", "type": "tmpfs"}]})
    assert config.uid is None
    assert config.gid is None


def test_load_from_dict_oci_root_defaults_to_unresolved_sentinel():
    """An oci-image root gets the OCI_USER_UNRESOLVED sentinel (not a concrete uid).

    The builder resolves the sentinel to the image's declared USER (or root,
    0/0) at build time; the loader only records that the value is pending.
    """
    config = ConfigLoader().load_from_dict({"name": "test", "mounts": [{"type": "oci", "image": "docker://alpine:3.19"}]})
    assert config.uid == OCI_USER_UNRESOLVED
    assert config.gid == OCI_USER_UNRESOLVED


def test_load_from_dict_oci_root_preserves_explicit_overrides():
    """An explicit uid/gid still wins over the OCI-root default of 0."""
    config = ConfigLoader().load_from_dict(
        {"name": "test", "mounts": [{"type": "oci", "image": "docker://alpine:3.19"}], "uid": 1000, "gid": 1000}
    )
    assert config.uid == 1000
    assert config.gid == 1000


def test_load_from_dict_non_oci_ro_bind_root_stays_host_user():
    """A host/bind root leaves uid/gid unset (run as the host user)."""
    config = ConfigLoader().load_from_dict({"name": "test", "mounts": [{"source": "/", "target": "/", "type": "ro-bind"}]})
    assert config.uid is None
    assert config.gid is None


def test_load_with_overrides_oci_image_defaults_to_unresolved_sentinel(tmp_path):
    """A CLI --oci-image root gets the sentinel unless --uid/--gid are given."""
    config_file = tmp_path / "oci.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    # No --uid/--gid: the oci image root gets the unresolved sentinel (resolved
    # by the builder to the image's declared USER, or root, 0/0).
    config = ConfigLoader().load_with_overrides(_make_run_args(oci_image="docker://alpine:3.19"), path=str(config_file))
    assert config.uid == OCI_USER_UNRESOLVED
    assert config.gid == OCI_USER_UNRESOLVED

    # Explicit --uid/--gid override the OCI-root sentinel.
    config = ConfigLoader().load_with_overrides(
        _make_run_args(oci_image="docker://alpine:3.19", uid=1000, gid=1000), path=str(config_file)
    )
    assert config.uid == 1000
    assert config.gid == 1000


def test_load_from_dict_uid_wrong_type_errors():
    """uid / gid must be integers; floats and bools are rejected."""
    with pytest.raises(ConfigValidationError, match="must be an integer"):
        ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/run", "type": "tmpfs"}], "uid": 1.5})
    with pytest.raises(ConfigValidationError, match="must be an integer"):
        ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/run", "type": "tmpfs"}], "gid": True})


def test_load_with_overrides_uid_gid_cli(tmp_path):
    """The --uid / --gid CLI flags override the config file values."""
    config_file = tmp_path / "uid.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - target: /run\n    type: tmpfs\nuid: 500\ngid: 500\n",
        encoding="utf-8",
    )
    args = argparse.Namespace(
        config=None,
        chdir=None,
        die_with_parent=True,
        new_session=True,
        uid=2000,
        gid=2001,
        hostname=None,
        timeout=None,
        bind=[],
        ro_bind=[],
        cap_add=[],
        cap_drop=[],
        unshare=[],
        env=[],
        unset_env=[],
        secret=[],
        secret_env=[],
    )

    config = ConfigLoader().load_with_overrides(args, path=str(config_file))

    assert config.uid == 2000
    assert config.gid == 2001


def test_load_with_overrides_no_uid_cli_keeps_config(tmp_path):
    """Without --uid / --gid, the config file values are unchanged."""
    config_file = tmp_path / "uid.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - target: /run\n    type: tmpfs\nuid: 700\ngid: 701\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(_make_run_args(), path=str(config_file))

    assert config.uid == 700
    assert config.gid == 701


def test_load_with_overrides_empty_mounts_with_cli_bind_succeeds(tmp_path):
    """A config file without mounts is rescued by a CLI --bind override."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args(["/host/src:/sandbox/src"]), path=str(config_file))

    assert len(config.mounts) == 2
    assert config.mounts[0].source == "/host/src"
    assert config.mounts[0].target == "/sandbox/src"
    assert config.mounts[0].type == "bind"
    assert config.mounts[1].type == "tmpfs" and config.mounts[1].target == "/run"


def test_load_with_overrides_empty_mounts_without_cli_bind_errors(tmp_path):
    """A config file without mounts and no CLI bind fails validation."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    with pytest.raises(ConfigValidationError, match="at least one mount point"):
        ConfigLoader().load_with_overrides(_make_run_args([]), path=str(config_file))


def test_load_from_dict_create_source():
    """create-source true/false parse into Mount.create_source; omitted defaults to False."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/a", "target": "/a", "type": "bind", "create-source": True},
            {"source": "/b", "target": "/b", "type": "ro-bind", "create-source": False},
            {"source": "/c", "target": "/c", "type": "bind"},
        ],
    }
    config = loader.load_from_dict(data)
    assert config.mounts[0].create_source is True
    assert config.mounts[1].create_source is False
    assert config.mounts[2].create_source is False


def test_load_from_dict_create_as():
    """create-as 'file'/'dir' parse into Mount.create_as; omitted defaults to 'dir'."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/a", "target": "/a", "type": "bind", "create-source": True, "create-as": "file"},
            {"source": "/b", "target": "/b", "type": "bind", "create-source": True, "create-as": "dir"},
            {"source": "/c", "target": "/c", "type": "bind", "create-source": True},
        ],
    }
    config = loader.load_from_dict(data)
    assert config.mounts[0].create_as == "file"
    assert config.mounts[1].create_as == "dir"
    assert config.mounts[2].create_as == "dir"


def test_load_from_dict_create_source_non_boolean_errors():
    """A non-boolean create-source (e.g. quoted 'true') is rejected."""
    loader = ConfigLoader()
    data = {"name": "test", "mounts": [{"source": "/a", "target": "/a", "type": "bind", "create-source": "true"}]}
    with pytest.raises(ConfigValidationError, match="boolean"):
        loader.load_from_dict(data)


def test_load_from_dict_create_source_on_sourceless_mount_errors():
    """create-source on a source-less mount type (tmpfs) is rejected."""
    loader = ConfigLoader()
    data = {"name": "test", "mounts": [{"target": "/tmp", "type": "tmpfs", "create-source": True}]}
    with pytest.raises(ConfigValidationError, match="only valid for"):
        loader.load_from_dict(data)


def test_load_from_dict_create_as_without_create_source_errors():
    """create-as without create-source: true is rejected."""
    loader = ConfigLoader()
    data = {"name": "test", "mounts": [{"source": "/a", "target": "/a", "type": "bind", "create-as": "file"}]}
    with pytest.raises(ConfigValidationError, match="only valid when"):
        loader.load_from_dict(data)


def test_load_from_dict_create_as_invalid_value_errors():
    """A create-as value other than 'dir'/'file' is rejected."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/a", "target": "/a", "type": "bind", "create-source": True, "create-as": "volume"},
        ],
    }
    with pytest.raises(ConfigValidationError, match="'dir' or 'file'"):
        loader.load_from_dict(data)


def test_load_from_dict_bind_try_parses():
    """`type: bind-try` parses into a Mount whose build() emits --bind-try."""

    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/a", "target": "/a", "type": "bind-try"},
            {"source": "/b", "target": "/b", "type": "ro-bind-try"},
            {"source": "/dev/sda", "target": "/dev/sda", "type": "dev-bind-try"},
        ],
    }
    config = loader.load_from_dict(data)
    assert config.mounts[0].type == "bind-try"
    assert config.mounts[0].build() == ["--bind-try", "/a", "/a"]
    assert config.mounts[1].build() == ["--ro-bind-try", "/b", "/b"]
    assert config.mounts[2].type == "dev-bind-try"
    assert config.mounts[2].device is False  # dev-bind-try still needs device=True


def test_load_from_dict_create_source_on_try_rejected():
    """create-source on a *-try type is rejected (mutual exclusivity for free)."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [{"source": "/a", "target": "/a", "type": "bind-try", "create-source": True}],
    }
    with pytest.raises(ConfigValidationError, match="only valid for bind, ro-bind and dev-bind"):
        loader.load_from_dict(data)


def test_load_from_dict_overlay_mount():
    """An overlay mount with the hyphenated overlay-src key parses into Mount."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {
                    "source": "/rw",
                    "workdir": "/wd",
                    "target": "/d",
                    "type": "overlay",
                    "overlay-src": ["/a", "/b"],
                }
            ],
        }
    )
    mount = config.mounts[0]
    assert mount.type == "overlay"
    assert mount.source == "/rw"
    assert mount.workdir == "/wd"
    assert mount.target == "/d"
    assert mount.overlay_src == ["/a", "/b"]


def test_load_from_dict_ro_overlay_mount():
    """A ro-overlay mount parses and builds the expected bwrap arguments."""
    config = ConfigLoader().load_from_dict(
        {"name": "test", "mounts": [{"target": "/d", "type": "ro-overlay", "overlay-src": ["/a", "/b"]}]}
    )
    assert config.mounts[0].build() == ["--overlay-src", "/a", "--overlay-src", "/b", "--ro-overlay", "/d"]


def test_load_from_dict_tmp_overlay_mount():
    """A tmp-overlay mount parses and builds the expected bwrap arguments."""
    config = ConfigLoader().load_from_dict(
        {"name": "test", "mounts": [{"target": "/d", "type": "tmp-overlay", "overlay-src": ["/a"]}]}
    )
    assert config.mounts[0].build() == ["--overlay-src", "/a", "--tmp-overlay", "/d"]


def test_load_from_dict_overlay_env_var_expansion_in_srcs():
    """Environment variables expand inside overlay-src list entries."""
    os.environ["OVL_TEST_DIR"] = "/envdir"
    try:
        config = ConfigLoader().load_from_dict(
            {
                "name": "test",
                "mounts": [
                    {
                        "source": "/rw",
                        "workdir": "/wd",
                        "target": "/d",
                        "type": "overlay",
                        "overlay-src": ["${OVL_TEST_DIR}/lower"],
                    }
                ],
            }
        )
        assert config.mounts[0].overlay_src == ["/envdir/lower"]
    finally:
        del os.environ["OVL_TEST_DIR"]


def test_load_from_dict_overlay_src_on_non_overlay_mount_errors():
    """overlay-src on a non-overlay mount type (bind) is rejected."""
    with pytest.raises(ConfigValidationError, match="only valid for overlay"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"source": "/s", "target": "/t", "type": "bind", "overlay-src": ["/a"]}]}
        )


def test_load_from_dict_workdir_on_non_overlay_mount_errors():
    """workdir on a non-overlay mount type (tmpfs) is rejected."""
    with pytest.raises(ConfigValidationError, match="only valid for overlay"):
        ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/t", "type": "tmpfs", "workdir": "/wd"}]})


def test_load_from_dict_source_on_ro_overlay_errors():
    """source on a ro-overlay mount is rejected (use overlay-src layers instead)."""
    with pytest.raises(ConfigValidationError, match="'source' is not valid"):
        ConfigLoader().load_from_dict(
            {
                "name": "test",
                "mounts": [{"source": "/s", "target": "/d", "type": "ro-overlay", "overlay-src": ["/a", "/b"]}],
            }
        )


def test_load_from_dict_overlay_src_wrong_type_errors():
    """overlay-src must be a list of non-empty strings."""
    with pytest.raises(ConfigValidationError, match="list of non-empty strings"):
        ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/d", "type": "ro-overlay", "overlay-src": "/a"}]})
    with pytest.raises(ConfigValidationError, match="list of non-empty strings"):
        ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/d", "type": "ro-overlay", "overlay-src": ["/a", ""]}]})


def test_load_from_dict_workdir_wrong_type_errors():
    """workdir must be a non-empty string."""
    with pytest.raises(ConfigValidationError, match="'workdir' must be a non-empty string"):
        ConfigLoader().load_from_dict(
            {
                "name": "test",
                "mounts": [{"source": "/rw", "workdir": 42, "target": "/d", "type": "overlay", "overlay-src": ["/a"]}],
            }
        )


def _make_overlay_run_args(overlay_ops: list) -> argparse.Namespace:
    """Build a minimal argparse.Namespace with an ordered overlay-ops list.

    Mimics what the CLI's _OverlayOpAction stores in namespace._overlay_ops.
    """
    return argparse.Namespace(
        config=None,
        chdir=None,
        die_with_parent=True,
        new_session=True,
        hostname=None,
        bind=[],
        ro_bind=[],
        cap_add=[],
        cap_drop=[],
        unshare=[],
        env=[],
        unset_env=[],
        _overlay_ops=overlay_ops,
    )


def test_load_with_overrides_overlay_cli_flags(tmp_path):
    """CLI --overlay-src/--overlay/--ro-overlay merge into overlay mounts in order."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    args = _make_overlay_run_args(
        [
            ("overlay-src", "/a"),
            ("overlay-src", "/b"),
            ("overlay", "/rw:/wd:/d"),
            ("overlay-src", "/c"),
            ("ro-overlay", "/ro"),
        ]
    )
    config = ConfigLoader().load_with_overrides(args, path=str(config_file))

    assert [m.type for m in config.mounts] == ["overlay", "ro-overlay", "tmpfs"]
    overlay, ro, run_mount = config.mounts
    assert run_mount.type == "tmpfs" and run_mount.target == "/run"
    assert (overlay.source, overlay.workdir, overlay.target) == ("/rw", "/wd", "/d")
    assert overlay.overlay_src == ["/a", "/b"]
    assert (ro.source, ro.workdir) == (None, None)
    assert ro.target == "/ro"
    assert ro.overlay_src == ["/c"]


def test_load_with_overrides_dangling_overlay_src_errors(tmp_path):
    """--overlay-src without a following overlay flag is rejected."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    args = _make_overlay_run_args([("overlay-src", "/a")])
    with pytest.raises(ConfigValidationError, match="no following"):
        ConfigLoader().load_with_overrides(args, path=str(config_file))


def test_load_with_overrides_malformed_overlay_value_errors(tmp_path):
    """--overlay with a value that is not SRC:WORKDIR:DEST is rejected."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    args = _make_overlay_run_args([("overlay", "/only-two:parts")])
    with pytest.raises(ConfigValidationError, match="SRC:WORKDIR:DEST"):
        ConfigLoader().load_with_overrides(args, path=str(config_file))


def test_load_with_overrides_malformed_tmp_overlay_value_errors(tmp_path):
    """--tmp-overlay with a value that is not a bare DEST is rejected."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    args = _make_overlay_run_args([("tmp-overlay", "/a:/b")])
    with pytest.raises(ConfigValidationError, match="expects DEST"):
        ConfigLoader().load_with_overrides(args, path=str(config_file))


def test_load_with_overrides_oci_image_mount(tmp_path):
    """A single --oci-image appends an oci mount carrying the reference as image."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args(oci_image="docker://alpine:3.19"), path=str(config_file))

    oci_mounts = [m for m in config.mounts if m.type == "oci"]
    assert len(oci_mounts) == 1
    assert oci_mounts[0].image == "docker://alpine:3.19"


def test_load_with_overrides_oci_image_coexists_with_config_mounts(tmp_path):
    """--oci-image adds an oci mount alongside the config's own mounts."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(_make_run_args(oci_image="docker://alpine:3.19"), path=str(config_file))

    types = [m.type for m in config.mounts]
    assert types.count("oci") == 1
    assert "tmpfs" in types


def test_load_with_overrides_pull_override_applies_to_oci_mounts(tmp_path):
    """--pull overrides the pull policy on the oci mount left after --oci-image wins the root.

    A config oci mount and a CLI --oci-image both target `/`, so only one root
    can survive; the CLI image wins (CLI overrides config). --pull then applies
    to that single oci mount.
    """
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - type: oci\n    image: docker://alpine:3.19\n    pull: never\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(
        _make_run_args(oci_image="docker://ubuntu:24.04", pull="newer"),
        path=str(config_file),
    )

    oci_mounts = sorted((m for m in config.mounts if m.type == "oci"), key=lambda m: m.image)
    # The config oci root was discarded; only the CLI image remains as root.
    assert [m.image for m in oci_mounts] == ["docker://ubuntu:24.04"]
    assert all(m.pull == "newer" for m in oci_mounts)


def test_load_with_overrides_oci_image_replaces_config_root(tmp_path):
    """A CLI --oci-image discards a config oci root (single-root invariant)."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - type: oci\n    image: docker://alpine:3.19\n    pull: never\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(
        _make_run_args(oci_image="docker://ubuntu:24.04"), path=str(config_file)
    )

    oci_mounts = sorted((m for m in config.mounts if m.type == "oci"), key=lambda m: m.image)
    assert [m.image for m in oci_mounts] == ["docker://ubuntu:24.04"]


def test_load_with_overrides_oci_image_discards_config_ro_bind_root(tmp_path):
    """A CLI --oci-image discards a config ro-bind / root (single-root invariant)."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - source: /\n    target: /\n    type: ro-bind\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(
        _make_run_args(oci_image="docker://alpine:3.19"), path=str(config_file)
    )

    types = [m.type for m in config.mounts]
    assert types.count("oci") == 1
    assert "ro-bind" not in types


def test_load_with_overrides_pull_only_touches_oci_mounts(tmp_path):
    """--pull leaves non-oci mounts untouched."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(_make_run_args(pull="newer"), path=str(config_file))

    # The tmpfs /run mount is unaffected; no oci mount was added.
    assert not any(m.type == "oci" for m in config.mounts)
    assert any(m.type == "tmpfs" for m in config.mounts)


def test_load_with_overrides_no_pull_keeps_config_policy(tmp_path):
    """Without --pull, an oci mount's config pull policy is preserved."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text(
        "name: test\nmounts:\n  - type: oci\n    image: docker://alpine:3.19\n    pull: never\n",
        encoding="utf-8",
    )

    config = ConfigLoader().load_with_overrides(_make_run_args(), path=str(config_file))

    oci_mounts = [m for m in config.mounts if m.type == "oci"]
    assert len(oci_mounts) == 1
    assert oci_mounts[0].pull == "never"


def test_load_from_dict_auto_inserts_tmpfs_run():
    """A config without a /run mount gets a tmpfs /run appended by the loader."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/", "target": "/", "type": "ro-bind"},
            {"target": "/proc", "type": "proc"},
        ],
    }
    config = loader.load_from_dict(data)
    assert [m.target for m in config.mounts] == ["/", "/proc", "/run"]
    run_mount = config.mounts[-1]
    assert run_mount.type == "tmpfs"
    assert run_mount.size == ""
    # Auto-inserted /run has no size, so it builds a size-less --tmpfs.
    assert run_mount.build() == ["--tmpfs", "/run"]


def test_load_from_dict_tmpfs_run_keeps_user_size():
    """A user-provided tmpfs /run is kept and its size honored."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/", "target": "/", "type": "ro-bind"},
            {"target": "/run", "type": "tmpfs", "size": "256M"},
        ],
    }
    config = loader.load_from_dict(data)
    run_mount = next(m for m in config.mounts if m.target == "/run")
    assert run_mount.type == "tmpfs"
    assert run_mount.size == "256M"
    # 256M = 268435456 bytes; --size must precede the --tmpfs it sizes.
    assert run_mount.build() == ["--size", "268435456", "--tmpfs", "/run"]


def test_load_from_dict_non_tmpfs_run_rejected():
    """A non-tmpfs /run (e.g. ro-bind) is rejected: /run must be writable tmpfs."""
    loader = ConfigLoader()
    data = {
        "name": "test",
        "mounts": [
            {"source": "/", "target": "/", "type": "ro-bind"},
            {"source": "/run", "target": "/run", "type": "ro-bind"},
        ],
    }
    with pytest.raises(ConfigValidationError, match="/run must be a tmpfs mount"):
        loader.load_from_dict(data)


def test_load_from_dict_run_as_dir_rejected():
    """Even a benign mount type like 'dir' on /run is rejected."""
    loader = ConfigLoader()
    data = {"name": "test", "mounts": [{"source": "/", "target": "/", "type": "ro-bind"}, {"target": "/run", "type": "dir"}]}
    with pytest.raises(ConfigValidationError, match="/run must be a tmpfs mount"):
        loader.load_from_dict(data)


def test_load_from_dict_empty_mounts_still_rejected_after_run_check():
    """_ensure_run_mount does not inject /run into an empty mount list, so the
    at-least-one-mount gate still rejects the config."""
    loader = ConfigLoader()
    data = {"name": "test", "mounts": []}
    with pytest.raises(ConfigValidationError, match="at least one mount point"):
        loader.load_from_dict(data)


# ───────────────────────────────────────────────────────────────────────────────
# CLI secret overrides (--secret / --secret-env)
# ───────────────────────────────────────────────────────────────────────────────


def test_load_with_overrides_secret_from_file(tmp_path):
    """--secret name=/path produces a file-source secret at /run/secrets/name."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args(secrets=["gh-token=/home/u/.config/gh/hosts.yml"]), path=str(config_file))

    assert len(config.secrets) == 1
    secret = config.secrets[0]
    assert secret.name == "gh-token"
    assert secret.source_file == "/home/u/.config/gh/hosts.yml"
    assert secret.source_command is None
    assert secret.env_var is None


def test_load_with_overrides_secret_from_command(tmp_path):
    """--secret name=cmd:ARGS tokenizes the command; the value is file-less."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args(secrets=["gh-token=cmd:gh auth token"]), path=str(config_file))

    assert len(config.secrets) == 1
    secret = config.secrets[0]
    assert secret.name == "gh-token"
    assert secret.source_file is None
    assert secret.source_command == ["gh", "auth", "token"]
    assert secret.env_var is None


def test_load_with_overrides_secret_env_export(tmp_path):
    """--secret-env NAME=VAR exports the secret inside the sandbox (opt-in)."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args(secrets=["gh-token=cmd:gh auth token"], secret_env=["gh-token=GH_TOKEN"]), path=str(config_file))

    assert len(config.secrets) == 1
    assert config.secrets[0].env_var == "GH_TOKEN"


def test_load_with_overrides_secret_env_applies_regardless_of_order(tmp_path):
    """--secret-env before --secret still matches by name."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    config = ConfigLoader().load_with_overrides(_make_run_args(secrets=["gh-token=cmd:gh auth token"], secret_env=["gh-token=GH_TOKEN"]), path=str(config_file))

    assert config.secrets[0].env_var == "GH_TOKEN"


def test_load_with_overrides_multiple_secrets(tmp_path):
    """Multiple --secret flags produce one secret each, in command-line order."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    args = _make_run_args(secrets=["a=cmd:echo one", "b=/path/two"], secret_env=["b=B"])
    config = ConfigLoader().load_with_overrides(args, path=str(config_file))

    assert [(s.name, s.source_command, s.source_file, s.env_var) for s in config.secrets] == [
        ("a", ["echo", "one"], None, None),
        ("b", None, "/path/two", "B"),
    ]


def test_load_with_overrides_secret_env_unknown_name_errors(tmp_path):
    """--secret-env referencing a name never declared with --secret is rejected."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    args = _make_run_args(secrets=["gh-token=cmd:gh auth token"], secret_env=["missing=GH_TOKEN"])
    with pytest.raises(ConfigValidationError, match="unknown secret 'missing'"):
        ConfigLoader().load_with_overrides(args, path=str(config_file))


def test_load_with_overrides_secret_without_separator_errors(tmp_path):
    """--secret without a NAME=SOURCE separator is rejected."""
    config_file = tmp_path / "sandbox.yaml"
    config_file.write_text("name: test\nmounts:\n  - target: /tmp\n    type: tmpfs\n", encoding="utf-8")

    args = _make_run_args(secrets=["no-separator"])
    with pytest.raises(ConfigValidationError, match="NAME=SOURCE"):
        ConfigLoader().load_with_overrides(args, path=str(config_file))


def test_load_from_dict_oci_mount_parses():
    """An oci mount parses its fields into the Mount dataclass as-is."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {
                    "image": "ubuntu:24.04",
                    "target": "/",
                    "type": "oci",
                    "pull": "newer",
                    "persist": True,
                    "reset": True,
                    "platform": "linux/amd64",
                }
            ],
        }
    )
    mount = config.mounts[0]
    assert mount.type == "oci"
    assert mount.image == "ubuntu:24.04"
    assert mount.target == "/"
    assert mount.pull == "newer"
    assert mount.persist is True
    assert mount.reset is True
    assert mount.platform == "linux/amd64"


def test_load_from_dict_oci_target_optional():
    """An oci mount without target parses (target defaults to "/" at build time)."""
    mount = ConfigLoader().load_from_dict(
        {"name": "test", "mounts": [{"image": "ubuntu:24.04", "type": "oci"}]}
    ).mounts[0]
    assert mount.type == "oci"
    assert mount.image == "ubuntu:24.04"
    assert mount.target is None


def test_load_from_dict_oci_image_required():
    """An oci mount without image is rejected."""
    with pytest.raises(ConfigValidationError, match="must be a non-empty string"):
        ConfigLoader().load_from_dict({"name": "test", "mounts": [{"target": "/", "type": "oci"}]})


def test_load_from_dict_oci_pull_restricted_values():
    """oci pull must be 'never' or 'newer'."""
    with pytest.raises(ConfigValidationError, match="'pull' must be"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"image": "ubuntu", "target": "/", "type": "oci", "pull": "always"}]}
        )


def test_load_from_dict_oci_persist_must_be_boolean():
    """oci persist must be a boolean."""
    with pytest.raises(ConfigValidationError, match="'persist' must be a boolean"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"image": "ubuntu", "target": "/", "type": "oci", "persist": "true"}]}
        )


def test_load_from_dict_oci_reset_must_be_boolean():
    """oci reset must be a boolean."""
    with pytest.raises(ConfigValidationError, match="'reset' must be a boolean"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"image": "ubuntu", "target": "/", "type": "oci", "reset": "yes"}]}
        )


def test_load_from_dict_oci_platform_must_be_string():
    """oci platform must be a non-empty string."""
    with pytest.raises(ConfigValidationError, match="'platform' must be"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"image": "ubuntu", "target": "/", "type": "oci", "platform": 42}]}
        )


def test_load_from_dict_oci_fields_rejected_on_other_types():
    """oci fields are rejected on non-oci mount types."""
    with pytest.raises(ConfigValidationError, match="only valid for 'oci'"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"target": "/data", "type": "bind", "image": "ubuntu"}]}
        )
    with pytest.raises(ConfigValidationError, match="only valid for 'oci'"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"target": "/data", "type": "bind", "pull": "never"}]}
        )
    with pytest.raises(ConfigValidationError, match="only valid for 'oci'"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"target": "/data", "type": "bind", "persist": True}]}
        )
    with pytest.raises(ConfigValidationError, match="only valid for 'oci'"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"target": "/data", "type": "bind", "reset": True}]}
        )
    with pytest.raises(ConfigValidationError, match="only valid for 'oci'"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"target": "/data", "type": "bind", "name": "cache"}]}
        )
    with pytest.raises(ConfigValidationError, match="only valid for 'oci'"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"target": "/data", "type": "bind", "platform": "linux/amd64"}]}
        )


def test_load_from_dict_oci_upper_rejected():
    """'upper' is not a valid oci field (the overlay upper is managed in the cache)."""
    with pytest.raises(ConfigValidationError, match="not a valid 'oci' mount field"):
        ConfigLoader().load_from_dict(
            {"name": "test", "mounts": [{"image": "ubuntu", "target": "/", "type": "oci", "upper": "/data/upper"}]}
        )


def test_load_from_dict_oci_mount_wins_over_ro_bind_root():
    """An oci mount on `/` discards a config `ro-bind / /` (the host root wins otherwise)."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {"source": "/", "target": "/", "type": "ro-bind"},
                {"image": "alpine:3.19", "target": "/", "type": "oci"},
            ],
        }
    )
    # Exactly one `/` mount remains, and it is the oci mount (dropped the ro-bind).
    root_mounts = [m for m in config.mounts if m.target == "/"]
    assert len(root_mounts) == 1
    assert root_mounts[0].type == "oci"
    assert root_mounts[0].image == "alpine:3.19"


def test_load_from_dict_oci_mount_wins_over_ro_bind_root_precedence():
    """The oci mount wins even when it appears before the config `ro-bind / /`."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {"image": "alpine:3.19", "target": "/", "type": "oci"},
                {"source": "/", "target": "/", "type": "ro-bind"},
            ],
        }
    )
    root_mounts = [m for m in config.mounts if m.target == "/"]
    assert len(root_mounts) == 1
    assert root_mounts[0].type == "oci"


def test_load_from_dict_oci_mount_with_implicit_root_wins():
    """An oci mount with no target (defaults to `/`) also wins over a `ro-bind / /`."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {"source": "/", "target": "/", "type": "ro-bind"},
                {"image": "alpine:3.19", "type": "oci"},
            ],
        }
    )
    # An oci mount with no target still claims the root (mirrors `_is_root`).
    root_mounts = [m for m in config.mounts if m.type == "oci" or m.target == "/"]
    assert len(root_mounts) == 1
    assert root_mounts[0].type == "oci"
    assert root_mounts[0].target is None


def test_load_from_dict_multiple_roots_keeps_first_when_no_oci():
    """Without an oci mount, a second `/` mount discards the earlier one (first wins)."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {"source": "/host", "target": "/", "type": "ro-bind"},
                {"source": "/other", "target": "/", "type": "bind"},
            ],
        }
    )
    root_mounts = [m for m in config.mounts if m.target == "/"]
    assert len(root_mounts) == 1
    assert root_mounts[0].source == "/host"
    assert root_mounts[0].type == "ro-bind"


def test_load_from_dict_single_root_unchanged():
    """A single `/` mount is left untouched (no resolution needed)."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {"source": "/host", "target": "/", "type": "ro-bind"},
                {"source": "/data", "target": "/data", "type": "bind"},
            ],
        }
    )
    root_mounts = [m for m in config.mounts if m.target == "/"]
    assert len(root_mounts) == 1
    assert root_mounts[0].source == "/host"


def test_load_from_dict_no_root_unchanged():
    """A config with no `/` mount is returned unchanged (no resolution needed)."""
    config = ConfigLoader().load_from_dict(
        {
            "name": "test",
            "mounts": [
                {"source": "/data", "target": "/data", "type": "bind"},
                {"source": "/other", "target": "/other", "type": "bind"},
            ],
        }
    )
    root_mounts = [m for m in config.mounts if m.target == "/"]
    assert root_mounts == []
