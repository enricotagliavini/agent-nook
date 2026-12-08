"""Tests for the oci mount type in Mount.build().

The oci materialization itself lives in ``agent_nook.sandbox.oci`` and is
exercised there; these tests cover the schema-level validation that
``Mount.build()`` performs *before* it lazily imports ``materialize``. Because
validation runs before the import, these tests are stable across the phases
that build up the oci feature (they do not depend on ``oci.py`` existing).
"""

import os
import sys

import pytest


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_nook.config.config import Mount


def test_mount_oci_field_defaults():
    """oci fields default to None/False and are inert on non-oci mounts."""
    mount = Mount(source="/host", target="/sandbox", type="bind")
    assert mount.image is None
    assert mount.platform is None
    assert mount.pull is None
    assert mount.persist is True


def test_mount_build_oci_requires_image():
    """An oci mount without image raises ValueError (before materialize)."""
    with pytest.raises(ValueError, match="image"):
        Mount(target="/", type="oci").build()


def test_mount_build_oci_invalid_target_type():
    """An oci mount with a non-string target raises ValueError (before materialize)."""
    with pytest.raises(ValueError, match="target"):
        Mount(image="ubuntu:24.04", target=123, type="oci").build()


def test_mount_build_oci_invalid_pull():
    """An oci mount with an invalid pull policy raises ValueError."""
    with pytest.raises(ValueError, match="pull"):
        Mount(image="ubuntu:24.04", target="/", pull="always", type="oci").build()


def test_mount_build_oci_rejects_overlay_fields():
    """oci mounts reject overlay_src/workdir, like other non-overlay types."""
    with pytest.raises(ValueError, match="does not support"):
        Mount(image="ubuntu:24.04", target="/", type="oci", overlay_src=["/a"]).build()
    with pytest.raises(ValueError, match="does not support"):
        Mount(image="ubuntu:24.04", target="/", type="oci", workdir="/wd").build()
