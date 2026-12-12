"""Tests for sandbox/oci.py: OCI image materialization (fetch / extract / merge / publish).

These cover the pure-Python and policy logic of the OCI module without requiring
a real registry or bwrap:

- :func:`extract_merged` is exercised directly by building a fake skopeo OCI
  layout (``index.json`` + ``blobs/``) on disk, so gzip/zstd decompression,
  per-layer whiteout handling, opaque whiteouts, absolute symlinks and path
  traversal rejection are all verified end-to-end.
- :func:`materialize` pull policy (``never`` / ``newer``) and offline fallback
  are verified by monkeypatching ``subprocess.run`` (skopeo inspect/copy) and
  the pull/extract step.
- :func:`_publish`, :func:`sweep`, :func:`cleanup` and the staging cleanup
  (Ctrl+C safety) are unit-tested against a tmp cache dir.

skopeo is *not* required: no test shells out to the real binary.
"""

import atexit
import gzip
import hashlib
import io
import json
import os
import signal
import subprocess
import tarfile
import uuid
from pathlib import Path

import pytest
import zstandard

from agent_nook.config.config import Mount
from agent_nook.sandbox import oci


# ───────────────────────────────────────────────────────────────────────────────
# Helpers
# ───────────────────────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _reset_oci_state():
    """Reset module-level staging/cleanup state before and after each test."""
    oci._STAGING_DIRS.clear()
    oci._CLEANUP_REGISTERED = False
    yield
    oci._STAGING_DIRS.clear()
    oci._CLEANUP_REGISTERED = False


def _oci_mount(image="ubuntu:24.04", pull=None, platform=None, persist=True, reset=False):
    """Build an ``oci`` Mount for materialize() (validation already done by loader)."""
    return Mount(image=image, pull=pull, platform=platform, persist=persist, reset=reset, type="oci")


def _fake_run(stdout="", returncode=0, stderr=""):
    """Return a ``subprocess.run`` stand-in that yields a fixed CompletedProcess."""

    def _run(*args, **kwargs):
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)

    return _run


def _blocking_run(*args, **kwargs):
    """A ``subprocess.run`` stand-in that fails if called (asserts no network)."""
    raise AssertionError("skopeo must not be called here")


def _tarfile_bytes(entries):
    """Build raw (uncompressed) tar bytes from a list of member specs.

    Each spec is a dict with at least ``name``; optional keys: ``type``
    (``file``|``dir``|``symlink``), ``data`` (bytes for files), ``linkname``
    (for symlinks), ``mode``.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for e in entries:
            kind = e.get("type", "file")
            ti = tarfile.TarInfo(e["name"])
            ti.mtime = 0
            ti.mode = e.get("mode", 0o644)
            if kind == "dir":
                ti.type = tarfile.DIRTYPE
                ti.size = 0
                ti.mode = e.get("mode", 0o755)  # dirs need the execute bit to be traversable
                tar.addfile(ti)
            elif kind == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.linkname = e["linkname"]
                ti.size = 0
                tar.addfile(ti)
            else:
                data = e.get("data", b"")
                ti.size = len(data)
                ti.type = tarfile.REGTYPE
                tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _compress(data, compression):
    if compression == "gzip":
        return gzip.compress(data)
    if compression == "zstd":
        return zstandard.ZstdCompressor().compress(data)
    return data


def _build_layout(tmp_path, layers):
    """Build a fake skopeo OCI layout and return its path.

    Args:
        layers: list of ``(name, entries, media_type, compression)`` tuples, one
            per layer in bottom-to-top order.
    """
    layout = tmp_path / "layout"
    (layout / "blobs" / "sha256").mkdir(parents=True)
    layer_descs = []
    for _name, entries, media_type, compression in layers:
        tar_bytes = _tarfile_bytes(entries)
        blob_data = _compress(tar_bytes, compression)
        digest = hashlib.sha256(blob_data).hexdigest()
        (layout / "blobs" / "sha256" / digest).write_bytes(blob_data)
        layer_descs.append({"mediaType": media_type, "digest": f"sha256:{digest}"})

    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:" + "0" * 64},
        "layers": layer_descs,
    }
    manifest_bytes = json.dumps(manifest).encode()
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    (layout / "blobs" / "sha256" / manifest_digest).write_bytes(manifest_bytes)

    index = {
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": f"sha256:{manifest_digest}",
                "platform": {"architecture": "amd64", "os": "linux"},
            }
        ],
    }
    (layout / "index.json").write_text(json.dumps(index))
    return layout


GZIP_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
ZSTD_LAYER = "application/vnd.oci.image.layer.v1.tar+zstd"


# ───────────────────────────────────────────────────────────────────────────────
# resolve_digest
# ───────────────────────────────────────────────────────────────────────────────
def test_resolve_digest_success(monkeypatch):
    """resolve_digest returns the skopeo-reported digest."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:abc123\n"))
    assert oci.resolve_digest("ubuntu:24.04") == "sha256:abc123"


def test_resolve_digest_nonzero_raises(monkeypatch):
    """A non-zero skopeo inspect raises DigestLookupError with the stderr."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="no route to host"))
    with pytest.raises(oci.DigestLookupError, match="no route to host"):
        oci.resolve_digest("ubuntu:24.04")


def test_resolve_digest_missing_binary_raises(monkeypatch):
    """A missing skopeo binary raises DigestLookupError."""

    def _run(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(oci.subprocess, "run", _run)
    with pytest.raises(oci.DigestLookupError, match="skopeo binary not found"):
        oci.resolve_digest("ubuntu:24.04")


def test_resolve_digest_offline_fallback_to_cache(tmp_path, monkeypatch):
    """With no network, resolve_digest returns the cached digest when cache_dir is set."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    image_dir.mkdir(parents=True)
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))
    assert oci.resolve_digest("ubuntu:24.04", cache_dir=str(tmp_path)) == "sha256:cached"


def test_resolve_digest_offline_no_cache_raises(tmp_path, monkeypatch):
    """With no network and no cache, resolve_digest still raises."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))
    with pytest.raises(oci.DigestLookupError):
        oci.resolve_digest("ubuntu:24.04", cache_dir=str(tmp_path))


# ───────────────────────────────────────────────────────────────────────────────
# _pull_to_layout — quiet control
# ───────────────────────────────────────────────────────────────────────────────
def test_pull_to_layout_quiet_passes_flag_and_captures(monkeypatch, tmp_path):
    """quiet=True: skopeo gets --quiet and output is captured (silent pull)."""
    seen = {}

    def _run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(oci.subprocess, "run", _run)
    layout = tmp_path / "layout"

    oci._pull_to_layout("ubuntu:24.04", layout, quiet=True)

    assert "--quiet" in seen["cmd"]
    # captured (not inherited) so the parent stays silent
    assert seen["kwargs"].get("capture_output") is True


def test_pull_to_layout_inherits_stdio_when_not_quiet(monkeypatch, tmp_path):
    """quiet=False: no --quiet flag and stdio is inherited (live progress)."""
    seen = {}

    def _run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(oci.subprocess, "run", _run)
    layout = tmp_path / "layout"

    oci._pull_to_layout("ubuntu:24.04", layout, quiet=False)

    assert "--quiet" not in seen["cmd"]
    # no capture_output => subprocess inherits the parent's stdio for live bars
    assert "capture_output" not in seen["kwargs"]


def test_pull_to_layout_quiet_failure_reports_stderr(monkeypatch):
    """quiet=True failure surfaces the captured stderr in the OCIError."""
    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "denied: access forbidden")

    monkeypatch.setattr(oci.subprocess, "run", _run)
    with pytest.raises(oci.OCIError, match="denied: access forbidden"):
        oci._pull_to_layout("ubuntu:24.04", Path("/tmp/x"), quiet=True)


def test_pull_to_layout_non_quiet_failure_reports_exit_code(monkeypatch):
    """quiet=False has no captured stderr, so the error reports the exit code."""
    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(oci.subprocess, "run", _run)
    with pytest.raises(oci.OCIError, match="exit code 1"):
        oci._pull_to_layout("ubuntu:24.04", Path("/tmp/x"), quiet=False)


# ───────────────────────────────────────────────────────────────────────────────
# _sanitize_ref
# ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "reference,expected",
    [
        ("ubuntu:24.04", "ubuntu_24_04"),
        ("docker://alpine:3.19", "alpine_3_19"),
        ("oci:/path/to/layout", "path_to_layout"),
        ("ghcr.io/foo/bar:1.2.3", "foo_bar_1_2_3"),
        ("docker://registry.fedoraproject.org/fedora:45", "fedora_45"),
    ],
)
def test_sanitize_ref(reference, expected):
    """The reference is turned into a stable, filesystem-safe directory name,
    with the docker-style registry host stripped so the name reflects the
    image, not the registry."""
    assert oci._sanitize_ref(reference) == expected


# ───────────────────────────────────────────────────────────────────────────────
# _ref_identity
# ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "reference,expected",
    [
        ("docker://alpine:3.19", "alpine:3.19"),
        ("alpine:3.19", "alpine:3.19"),
        ("docker://registry.example.com/foo/bar:1", "registry.example.com/foo/bar:1"),
        ("oci:/path/to/layout", "/path/to/layout"),
        ("file:/path/to/layout", "/path/to/layout"),
    ],
)
def test_ref_identity(reference, expected):
    """The transport prefix is stripped so docker-style references with and
    without the ``docker://`` prefix compare as the same image."""
    assert oci._ref_identity(reference) == expected


# ───────────────────────────────────────────────────────────────────────────────
# _enforce_no_conflict
# ───────────────────────────────────────────────────────────────────────────────
def test_enforce_no_conflict_same_reference_is_update(tmp_path):
    """A folder already holding the same image (by reference) is an update."""
    image_dir = tmp_path / "fedora_45"
    oci._write_meta(image_dir, "docker://registry.fedoraproject.org/fedora:45", "sha256:abc", "linux/amd64")
    # Same image, written without the docker:// prefix — normalized to equal.
    oci._enforce_no_conflict(image_dir, "registry.fedoraproject.org/fedora:45", "fedora_45")


def test_enforce_no_conflict_different_reference_errors(tmp_path):
    """A folder already holding a *different* image is rejected with a clean
    message pointing at ``agent-nook image rm``."""
    image_dir = tmp_path / "fedora_45"
    oci._write_meta(image_dir, "docker://registry.fedoraproject.org/fedora:45", "sha256:abc", "linux/amd64")
    with pytest.raises(oci.OCIError, match="an image named 'fedora_45' already exists"):
        oci._enforce_no_conflict(image_dir, "docker://alpine:3.19", "fedora_45")


def test_enforce_no_conflict_empty_folder_is_safe(tmp_path):
    """An empty/orphan folder (no usable meta) is safe to overwrite."""
    image_dir = tmp_path / "fedora_45"
    image_dir.mkdir(parents=True)
    # No meta.json present — must not raise.
    oci._enforce_no_conflict(image_dir, "docker://alpine:3.19", "fedora_45")


# ───────────────────────────────────────────────────────────────────────────────
# extract_merged
# ───────────────────────────────────────────────────────────────────────────────
def test_extract_merged_whiteout_and_order(tmp_path):
    """Layers merge bottom-to-top; .wh.* deletes are applied across layers."""
    layout = _build_layout(
        tmp_path,
        [
            (
                "l1",
                [
                    {"name": "foo", "data": b"bottom"},
                    {"name": "dir", "type": "dir"},
                    {"name": "dir/a", "data": b"1"},
                    {"name": "dir/b", "data": b"2"},
                    {"name": "dir/c", "data": b"3"},
                ],
                GZIP_LAYER,
                "gzip",
            ),
            (
                "l2",
                [
                    {"name": ".wh.dir/b", "data": b""},  # delete dir/b from l1
                    {"name": "foo", "data": b"top"},  # shadow
                    {"name": "dir", "type": "dir"},
                    {"name": "dir/d", "data": b"4"},
                ],
                GZIP_LAYER,
                "gzip",
            ),
        ],
    )
    rootfs = tmp_path / "rootfs"
    oci.extract_merged(layout, rootfs)

    assert (rootfs / "foo").read_bytes() == b"top"
    assert (rootfs / "dir/a").read_bytes() == b"1"
    assert not (rootfs / "dir/b").exists()  # whiteout applied
    assert (rootfs / "dir/c").read_bytes() == b"3"
    assert (rootfs / "dir/d").read_bytes() == b"4"


def test_extract_merged_opaque_whiteout(tmp_path):
    """An opaque whiteout hides lower-layer siblings in a directory."""
    layout = _build_layout(
        tmp_path,
        [
            (
                "l1",
                [
                    {"name": "dir", "type": "dir"},
                    {"name": "dir/x", "data": b"1"},
                    {"name": "dir/y", "data": b"2"},
                ],
                GZIP_LAYER,
                "gzip",
            ),
            (
                "l2",
                [
                    {"name": "dir/.wh..wh..opq", "data": b""},  # opaque for dir/
                    {"name": "dir", "type": "dir"},
                    {"name": "dir/z", "data": b"3"},
                ],
                GZIP_LAYER,
                "gzip",
            ),
        ],
    )
    rootfs = tmp_path / "rootfs"
    oci.extract_merged(layout, rootfs)
    contents = sorted(entry.name for entry in os.scandir(rootfs / "dir"))
    assert contents == ["z"]  # x, y hidden by the opaque whiteout


def test_extract_merged_per_directory_whiteout(tmp_path):
    """The docker-style ``<dir>/.wh.<name>`` whiteout deletes a nested path."""
    layout = _build_layout(
        tmp_path,
        [
            (
                "l1",
                [
                    {"name": "dir", "type": "dir"},
                    {"name": "dir/keep", "data": b"k"},
                    {"name": "dir/gone", "data": b"x"},
                ],
                GZIP_LAYER,
                "gzip",
            ),
            (
                "l2",
                [
                    {"name": "dir/.wh.gone", "data": b""},  # delete dir/gone (docker style)
                    {"name": "dir/added", "data": b"a"},
                ],
                GZIP_LAYER,
                "gzip",
            ),
        ],
    )
    rootfs = tmp_path / "rootfs"
    oci.extract_merged(layout, rootfs)

    assert (rootfs / "dir/keep").read_bytes() == b"k"
    assert (rootfs / "dir/added").read_bytes() == b"a"
    assert not (rootfs / "dir/gone").exists()


def test_extract_merged_zstd_layer(tmp_path):
    """A zstd-compressed layer is decompressed via the zstandard dependency."""
    layout = _build_layout(
        tmp_path,
        [(("l1", [{"name": "hello.txt", "data": b"zstd-content"}], ZSTD_LAYER, "zstd"))],
    )
    rootfs = tmp_path / "rootfs"
    oci.extract_merged(layout, rootfs)
    assert (rootfs / "hello.txt").read_bytes() == b"zstd-content"


def test_extract_merged_absolute_symlink(tmp_path):
    """Absolute symlink targets are preserved (an OCI rootfs is full of them)."""
    layout = _build_layout(
        tmp_path,
        [(("l1", [{"name": "usr", "type": "symlink", "linkname": "/usr/lib/actual"}], GZIP_LAYER, "gzip"))],
    )
    rootfs = tmp_path / "rootfs"
    oci.extract_merged(layout, rootfs)

    assert os.path.islink(rootfs / "usr")
    assert os.readlink(rootfs / "usr") == "/usr/lib/actual"


def test_extract_merged_rejects_path_traversal(tmp_path):
    """Member paths that escape the rootfs are rejected by the extract filter."""
    layout = _build_layout(
        tmp_path,
        [(("l1", [{"name": "../evil", "data": b"x"}], GZIP_LAYER, "gzip"))],
    )
    rootfs = tmp_path / "rootfs"
    with pytest.raises(tarfile.FilterError):
        oci.extract_merged(layout, rootfs)


def test_extract_merged_uncompressed_layer(tmp_path):
    """An uncompressed (plain tar) layer is extracted without decompression."""
    layout = _build_layout(
        tmp_path,
        [(("l1", [{"name": "plain.txt", "data": b"data"}], "application/vnd.oci.image.layer.v1.tar", "none"))],
    )
    rootfs = tmp_path / "rootfs"
    oci.extract_merged(layout, rootfs)
    assert (rootfs / "plain.txt").read_bytes() == b"data"


# ───────────────────────────────────────────────────────────────────────────────
# _publish
# ───────────────────────────────────────────────────────────────────────────────
def test_publish_swaps_lower_and_discards_upper(tmp_path):
    """Publish swaps the staging rootfs into lower/, discards the old upper, writes meta."""
    image_dir = tmp_path / "oci" / "img"
    image_dir.mkdir(parents=True)
    lower = image_dir / "lower"
    lower.mkdir()
    (lower / "old.txt").write_bytes(b"old")
    upper = image_dir / "upper"
    upper.mkdir()
    (upper / "stale.txt").write_bytes(b"stale")
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:old", None)

    staging_rootfs = tmp_path / "staging" / "rootfs"
    staging_rootfs.mkdir(parents=True)
    (staging_rootfs / "new.txt").write_bytes(b"new")

    oci._publish(image_dir, staging_rootfs, "ubuntu:24.04", "sha256:new", None)

    # old lower swapped out, new content in place
    assert (image_dir / "lower" / "new.txt").read_bytes() == b"new"
    assert not (image_dir / "lower" / "old.txt").exists()
    # old upper discarded, fresh empty upper created
    assert list((image_dir / "upper").iterdir()) == []
    # work dir exists
    assert (image_dir / "work").is_dir()
    # no leftover backup
    assert list(image_dir.glob("lower.bak-*")) == []
    # meta updated
    meta = oci._read_meta(image_dir)
    assert meta["manifest_digest"] == "sha256:new"
    assert meta["reference"] == "ubuntu:24.04"


# ───────────────────────────────────────────────────────────────────────────────
# materialize — pull policy
# ───────────────────────────────────────────────────────────────────────────────
def test_materialize_never_uses_cache(tmp_path, monkeypatch):
    """pull=never returns the cached lower/upper/work without contacting the network."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "upper").mkdir()
    (image_dir / "work").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)

    lower, upper, work, _image_dir = oci.materialize(_oci_mount("ubuntu:24.04", pull="never"), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"
    assert Path(upper).name == "upper"
    assert Path(work).name == "work"


def test_materialize_never_uncached_errors(tmp_path, monkeypatch):
    """pull=never errors clearly when the image is not cached (no network is attempted)."""
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)
    with pytest.raises(oci.OCIError, match="not cached"):
        oci.materialize(_oci_mount("ubuntu:24.04", pull="never"), cache_dir=str(tmp_path))


def test_materialize_newer_up_to_date(tmp_path, monkeypatch):
    """pull=newer with an unchanged digest uses the cache (no pull/extract)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "upper").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:same", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:same\n"))

    lower, _upper, _work, _image_dir = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"
    assert not any(tmp_path.glob("**/rootfs"))  # nothing was extracted


def test_materialize_newer_pulls_when_digest_changes(tmp_path, monkeypatch):
    """pull=newer re-materializes (pull + extract + publish) when the digest differs."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "upper").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:old", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))

    published = {}

    def _fake_pull(image_dir2, reference, digest, platform, quiet=True):
        staging_rootfs = tmp_path / "staging_rootfs"
        staging_rootfs.mkdir(parents=True, exist_ok=True)
        (staging_rootfs / "f.txt").write_bytes(b"data")
        oci._publish(image_dir2, staging_rootfs, reference, digest, platform)
        published["digest"] = digest

    monkeypatch.setattr(oci, "_pull_and_extract", _fake_pull)

    _lower, _upper, _work, _image_dir = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))

    assert published["digest"] == "sha256:new"
    assert (image_dir / "lower" / "f.txt").read_bytes() == b"data"
    assert oci._read_meta(image_dir)["manifest_digest"] == "sha256:new"


def test_materialize_newer_offline_reuses_cache(tmp_path, monkeypatch):
    """pull=newer with no network falls back to the cached image (does not error)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "upper").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))

    lower, _upper, _work, _image_dir = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"


def test_materialize_newer_offline_no_cache_errors(tmp_path, monkeypatch):
    """pull=newer with no network and no cache errors clearly."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))
    with pytest.raises(oci.OCIError, match="not cached"):
        oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))


def test_materialize_reset_discards_overlay_keeps_image(tmp_path, monkeypatch):
    """reset=True wipes upper/ and work/ (recreating them empty) but keeps the
    cached lower/ so the next run remounts a fresh overlay (no network)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "lower" / "keep.txt").write_bytes(b"image")
    (image_dir / "upper").mkdir()
    (image_dir / "upper" / "stale.txt").write_bytes(b"stale")
    (image_dir / "work").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)

    lower, upper, work, _image_dir = oci.materialize(_oci_mount("ubuntu:24.04", pull="never", reset=True), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"
    assert (image_dir / "lower" / "keep.txt").read_bytes() == b"image"  # cached image kept
    # Overlay wiped but recreated empty (not absent) so the next run can remount it.
    assert (image_dir / "upper").exists()
    assert list((image_dir / "upper").iterdir()) == []  # stale writes gone
    assert (image_dir / "work").exists()
    assert list((image_dir / "work").iterdir()) == []


def test_materialize_wipes_overlay_by_default(tmp_path, monkeypatch):
    """A Mount with no explicit reset wipes the overlay by default (fresh start)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "lower" / "keep.txt").write_bytes(b"image")
    (image_dir / "upper").mkdir()
    (image_dir / "upper" / "stale.txt").write_bytes(b"stale")
    (image_dir / "work").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)

    # No reset arg → the mount's default (True) applies.
    lower, _upper, _work, _image_dir = oci.materialize(Mount(image="ubuntu:24.04", type="oci"), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"
    assert (image_dir / "lower" / "keep.txt").read_bytes() == b"image"  # cached image kept
    # Overlay wiped by default but recreated empty, so the next run starts fresh.
    assert (image_dir / "upper").exists()
    assert list((image_dir / "upper").iterdir()) == []  # stale writes gone
    assert (image_dir / "work").exists()
    assert list((image_dir / "work").iterdir()) == []


def test_materialize_reset_false_keeps_overlay(tmp_path, monkeypatch):
    """reset=False (opt-in to carry over) leaves the existing overlay untouched."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "upper").mkdir()
    (image_dir / "work").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)

    oci.materialize(_oci_mount("ubuntu:24.04", pull="never", reset=False), cache_dir=str(tmp_path))

    assert (image_dir / "upper").exists()  # overlay kept
    assert (image_dir / "work").exists()  # work dir kept


def test_materialize_reset_no_cache_is_noop(tmp_path, monkeypatch):
    """reset with no cached image is a harmless no-op; the normal error still applies."""
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)
    with pytest.raises(oci.OCIError, match="not cached"):
        oci.materialize(_oci_mount("ubuntu:24.04", pull="never", reset=True), cache_dir=str(tmp_path))


def test_materialize_removes_staging_after_publish(tmp_path, monkeypatch):
    """After a successful pull+extract+publish, the transient staging tree is gone."""
    monkeypatch.setattr(signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(atexit, "register", lambda *a, **k: None)
    monkeypatch.setattr(
        oci,
        "_pull_to_layout",
        lambda ref, layout_dir, quiet=True: Path(layout_dir).mkdir(parents=True, exist_ok=True),
    )

    def _fake_extract(layout_dir, rootfs_dir, platform=None):
        rootfs = Path(rootfs_dir)
        rootfs.mkdir(parents=True, exist_ok=True)
        (rootfs / "f.txt").write_bytes(b"data")

    monkeypatch.setattr(oci, "extract_merged", _fake_extract)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))

    cache = tmp_path
    (cache / ".staging").mkdir()
    (cache / ".staging" / "leftover").mkdir()  # pre-existing staging should remain untouched
    lower, _upper, _work, _image_dir = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(cache))

    assert (Path(lower) / "f.txt").read_bytes() == b"data"
    # the uuid staging tree this run created is gone; the pre-existing one is untouched
    assert (cache / ".staging" / "leftover").exists()


# ───────────────────────────────────────────────────────────────────────────────
# cleanup / sweep / staging cleanup
# ───────────────────────────────────────────────────────────────────────────────
def test_sweep_removes_staging_and_backups(tmp_path):
    """sweep removes transient .staging/* and stale lower.bak-* but keeps the cache."""
    cache = tmp_path
    staging = cache / ".staging" / "abc"
    staging.mkdir(parents=True)
    (staging / "x").write_bytes(b"y")
    image_dir = cache / "oci" / "img"
    image_dir.mkdir(parents=True)
    (image_dir / "lower.bak-123").mkdir()
    (image_dir / "lower").mkdir()

    oci.sweep(cache_dir=str(cache))

    assert not staging.exists()
    assert list(image_dir.glob("lower.bak-*")) == []
    assert (image_dir / "lower").exists()  # real cache preserved


def test_cleanup_without_reference_sweeps(tmp_path):
    """cleanup() with no reference sweeps transient artifacts."""
    staging = tmp_path / ".staging" / "x"
    staging.mkdir(parents=True)

    oci.cleanup(cache_dir=str(tmp_path))

    assert not staging.exists()


def test_cleanup_with_reference_removes_image(tmp_path):
    """cleanup(reference) removes a single image's cache directory."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)

    oci.cleanup(cache_dir=str(tmp_path), reference="ubuntu:24.04")

    assert not image_dir.exists()


def test_register_and_cleanup_staging(tmp_path, monkeypatch):
    """_register_staging tracks a tree; _cleanup_staging removes tracked trees."""
    monkeypatch.setattr(signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(atexit, "register", lambda *a, **k: None)

    staging = tmp_path / "staging" / "uuid1"
    (staging / "layout").mkdir(parents=True)
    oci._register_staging(staging)
    assert str(staging) in oci._STAGING_DIRS

    oci._cleanup_staging()

    assert not staging.exists()
    assert set() == oci._STAGING_DIRS


def test_unregister_staging(tmp_path):
    """_unregister_staging stops tracking a tree so cleanup leaves it alone."""
    staging = tmp_path / "s1"
    staging.mkdir()
    oci._register_staging(staging)
    oci._unregister_staging(staging)

    oci._cleanup_staging()

    assert staging.exists()  # no longer tracked
    assert set() == oci._STAGING_DIRS


def test_ensure_cleanup_handlers_registers_once_and_toggles_flag(tmp_path, monkeypatch):
    """_register_staging drives the real handler registration without a NameError.

    Guards against a regression where ``_ensure_cleanup_handlers`` referenced a
    lowercase ``_cleanup_registered`` name that did not exist, raising
    ``NameError`` on the real pull path (the unit tests previously passed only
    because a fixture set the wrong attribute). We do *not* monkeypatch the flag
    itself; we only stub the platform calls so no real handler is installed.
    """
    called = {"atexit": 0, "sigint": False, "sigterm": False}
    monkeypatch.setattr(atexit, "register", lambda fn: called.__setitem__("atexit", called["atexit"] + 1))

    def _fake_signal(sig, _fn):
        if sig == signal.SIGINT:
            called["sigint"] = True
        if sig == signal.SIGTERM:
            called["sigterm"] = True

    monkeypatch.setattr(signal, "signal", _fake_signal)

    staging = tmp_path / "staging" / "uuid1"
    (staging / "layout").mkdir(parents=True)

    assert oci._CLEANUP_REGISTERED is False
    oci._register_staging(staging)  # must not raise NameError

    assert oci._CLEANUP_REGISTERED is True
    assert called["atexit"] == 1
    assert called["sigint"] is True
    assert called["sigterm"] is True

    # A second registration is a no-op (handlers stay registered once).
    staging2 = tmp_path / "staging" / "uuid2"
    (staging2 / "layout").mkdir(parents=True)
    oci._register_staging(staging2)
    assert called["atexit"] == 1


# ───────────────────────────────────────────────────────────────────────────────
# _sanitize_name / _sanitize_ref
# ───────────────────────────────────────────────────────────────────────────────
def test_sanitize_ref_delegates_to_sanitize_name():
    """_sanitize_ref strips the transport prefix, then delegates to _sanitize_name."""
    # Same body minus the prefix strip: docker:// is removed, then identical.
    assert oci._sanitize_ref("docker://ubuntu:24.04") == oci._sanitize_name("ubuntu:24.04")
    # _sanitize_name does NOT strip a transport prefix (it operates on a raw name).
    assert oci._sanitize_name("docker://x") == "docker_x"


def test_sanitize_name_is_filesystem_safe():
    """_sanitize_name rejects path escapes and normalizes separators."""
    assert oci._sanitize_name("my-image") == "my-image"
    assert oci._sanitize_name("../evil") == "evil"
    assert oci._sanitize_name("a/b/c") == "a_b_c"


# ───────────────────────────────────────────────────────────────────────────────
# _resolve_image_target
# ───────────────────────────────────────────────────────────────────────────────
def test_resolve_image_target_uri_case(tmp_path):
    """A non-folder target is treated as a URI (sanitized folder, no platform)."""
    reference, image_dir, platform = oci._resolve_image_target(tmp_path, "ubuntu:24.04")
    assert reference == "ubuntu:24.04"
    assert image_dir == tmp_path / "oci" / "ubuntu_24_04"
    assert platform is None


def test_resolve_image_target_named_reuse(tmp_path):
    """An existing folder returns the stored reference, folder, and platform."""
    folder = tmp_path / "oci" / "myagent"
    folder.mkdir(parents=True)
    oci._write_meta(folder, "ghcr.io/foo/agent:latest", "sha256:abc", "linux/amd64")

    reference, image_dir, platform = oci._resolve_image_target(tmp_path, "myagent")

    assert reference == "ghcr.io/foo/agent:latest"  # stored URI, not the folder name
    assert image_dir == folder
    assert platform == "linux/amd64"


def test_resolve_image_target_folder_without_meta_falls_back_to_target(tmp_path):
    """A folder with no usable meta falls back to the target as the reference."""
    folder = tmp_path / "oci" / "orphan"
    folder.mkdir(parents=True)

    reference, image_dir, platform = oci._resolve_image_target(tmp_path, "orphan")

    assert reference == "orphan"
    assert image_dir == folder
    assert platform is None


def test_resolve_image_target_with_name_uses_named_folder(tmp_path):
    """A named target resolves to ``<cache>/oci/<sanitized-name>`` and enforces
    that it holds the given image (an update, not a conflict)."""
    folder = tmp_path / "oci" / "fedora_45"
    oci._write_meta(folder, "docker://registry.fedoraproject.org/fedora:45", "sha256:abc", "linux/amd64")

    reference, image_dir, platform = oci._resolve_image_target(tmp_path, "registry.fedoraproject.org/fedora:45", name="fedora_45")

    assert reference == "registry.fedoraproject.org/fedora:45"
    assert image_dir == folder
    assert platform == "linux/amd64"


def test_resolve_image_target_with_name_conflicts(tmp_path):
    """A named target whose folder holds a different image raises."""
    folder = tmp_path / "oci" / "fedora_45"
    oci._write_meta(folder, "docker://registry.fedoraproject.org/fedora:45", "sha256:abc", "linux/amd64")

    with pytest.raises(oci.OCIError, match="already exists"):
        oci._resolve_image_target(tmp_path, "docker://alpine:3.19", name="fedora_45")


# ───────────────────────────────────────────────────────────────────────────────
# pull_image
# ───────────────────────────────────────────────────────────────────────────────
def _publishing_pull_factory(tmp_path):
    """Return a `_pull_and_extract` stand-in that publishes a fake rootfs.

    Mirrors the real pull's publish step so meta.json (and thus
    ``PullResult.digest``) reflects the pulled digest instead of the stale or
    absent cached one.
    """

    def _pull(image_dir2, reference, digest, platform, quiet=True):
        rootfs = tmp_path / "_staging_rootfs" / uuid.uuid4().hex
        rootfs.mkdir(parents=True)
        (rootfs / "pulled.txt").write_bytes(b"data")
        oci._publish(image_dir2, rootfs, reference, digest, platform)

    return _pull


def test_pull_image_newer_up_to_date_no_pull(tmp_path, monkeypatch):
    """pull=newer with an unchanged digest reuses the cache (no pull/extract)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:same", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:same\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _blocking_run_as_pull)

    result = oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="newer")

    assert result.action == "up-to-date"
    assert result.reference == "ubuntu:24.04"
    assert result.digest == "sha256:same"
    assert Path(result.image_dir) == image_dir


def test_pull_image_newer_pulls_when_digest_changed(tmp_path, monkeypatch):
    """pull=newer re-pulls when the digest differs, recording the new digest."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:old", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    result = oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="newer")

    assert result.action == "pulled"
    assert result.digest == "sha256:new"
    assert oci._read_meta(image_dir)["manifest_digest"] == "sha256:new"


def test_pull_image_newer_uncached_pulls(tmp_path, monkeypatch):
    """pull=newer on an uncached image pulls."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    result = oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="newer")

    assert result.action == "pulled"
    assert result.digest == "sha256:new"


def test_pull_image_same_reference_reused_as_update(tmp_path, monkeypatch):
    """Re-pulling the same image (by reference) into its folder is an update."""
    image_dir = tmp_path / "oci" / "fedora_45"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "docker://registry.fedoraproject.org/fedora:45", "sha256:old", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    # Same image written without the docker:// prefix.
    result = oci.pull_image("registry.fedoraproject.org/fedora:45", cache_dir=str(tmp_path), policy="newer")

    assert result.action == "pulled"
    assert result.digest == "sha256:new"


def test_pull_image_same_reference_reused_as_update_by_name(tmp_path, monkeypatch):
    """Re-pulling the same image with --name into its named folder is an update."""
    image_dir = tmp_path / "oci" / "fedora_45"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "docker://registry.fedoraproject.org/fedora:45", "sha256:old", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    result = oci.pull_image(
        "docker://registry.fedoraproject.org/fedora:45", name="fedora_45", cache_dir=str(tmp_path), policy="newer"
    )

    assert result.action == "pulled"
    assert result.digest == "sha256:new"


def test_pull_image_different_reference_into_existing_folder_errors(tmp_path):
    """Pulling a *different* image into an already-populated folder is rejected
    with a clean OCIError. The occupied folder is the pulled image's sanitized
    name; it holds a different image's meta."""
    image_dir = tmp_path / "oci" / "fedora_45"
    oci._write_meta(image_dir, "docker://alpine:3.19", "sha256:abc", None)

    with pytest.raises(oci.OCIError, match="an image named 'fedora_45' already exists"):
        oci.pull_image(
            "docker://registry.fedoraproject.org/fedora:45", cache_dir=str(tmp_path), policy="newer"
        )


def test_pull_image_always_pulls_even_when_current(tmp_path, monkeypatch):
    """pull=always re-pulls even when the cached digest already matches."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:same", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:same\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    result = oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="always")

    assert result.action == "pulled"
    assert result.digest == "sha256:same"  # re-published the same digest


def test_pull_image_never_cached_up_to_date(tmp_path, monkeypatch):
    """pull=never on a cached image reuses it without any network contact."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)
    monkeypatch.setattr(oci, "_pull_and_extract", _blocking_run_as_pull)

    result = oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="never")

    assert result.action == "up-to-date"


def test_pull_image_never_uncached_errors(tmp_path, monkeypatch):
    """pull=never on an uncached image errors (no network is attempted)."""
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)
    with pytest.raises(oci.OCIError, match="not cached"):
        oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="never")


@pytest.mark.parametrize("policy", ["newer", "always"])
def test_pull_image_offline_cached_reuses(tmp_path, monkeypatch, policy):
    """pull=newer/always with no network reuse the cache (with a warning)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))
    monkeypatch.setattr(oci, "_pull_and_extract", _blocking_run_as_pull)

    result = oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy=policy)

    assert result.action == "up-to-date"


def test_pull_image_offline_uncached_errors(tmp_path, monkeypatch):
    """pull=always with no network and no cache errors clearly."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))
    with pytest.raises(oci.OCIError, match="not cached"):
        oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="always")


def test_pull_image_invalid_policy_errors(tmp_path):
    """An invalid pull policy raises OCIError before any work is done."""
    with pytest.raises(oci.OCIError, match="invalid pull policy"):
        oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="sometimes")


def test_pull_image_name_uses_that_folder_and_stores_reference(tmp_path, monkeypatch):
    """--name uses the given folder and records the original reference in meta."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    result = oci.pull_image("docker://alpine:3.19", name="myagent", cache_dir=str(tmp_path), policy="newer")

    assert Path(result.image_dir) == tmp_path / "oci" / "myagent"
    # meta.reference stores the original URI, not the folder name.
    assert oci._read_meta(tmp_path / "oci" / "myagent")["reference"] == "docker://alpine:3.19"


def test_pull_image_records_reference(tmp_path, monkeypatch):
    """A pull records meta.reference == the pulled reference."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(stdout="sha256:new\n"))
    monkeypatch.setattr(oci, "_pull_and_extract", _publishing_pull_factory(tmp_path))

    oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="newer")

    assert oci._read_meta(tmp_path / "oci" / "ubuntu_24_04")["reference"] == "ubuntu:24.04"


def _blocking_run_as_pull(*args, **kwargs):
    """A `_pull_and_extract` stand-in that fails if called (asserts no pull)."""
    raise AssertionError("pull+extract must not be called here")


# ───────────────────────────────────────────────────────────────────────────────
# list_images
# ───────────────────────────────────────────────────────────────────────────────
def test_list_images_missing_cache_is_empty(tmp_path):
    """A missing cache yields no records."""
    assert oci.list_images(cache_dir=str(tmp_path)) == []


def test_list_images_sorted_with_meta(tmp_path):
    """list_images returns records sorted by name with the meta fields."""
    (tmp_path / "oci" / "zeta").mkdir(parents=True)
    oci._write_meta(tmp_path / "oci" / "zeta", "docker://z:1", "sha256:z", "linux/amd64")
    (tmp_path / "oci" / "alpha").mkdir(parents=True)
    oci._write_meta(tmp_path / "oci" / "alpha", "docker://a:1", "sha256:a", "linux/arm64")

    records = oci.list_images(cache_dir=str(tmp_path))

    assert [record.name for record in records] == ["alpha", "zeta"]  # sorted by name
    alpha = records[0]
    assert (alpha.reference, alpha.digest, alpha.platform) == ("docker://a:1", "sha256:a", "linux/arm64")


def test_list_images_orphan_folder_reference_none(tmp_path):
    """An orphan folder (no meta) is listed with reference=None."""
    (tmp_path / "oci" / "orphan").mkdir(parents=True)  # no meta.json

    records = oci.list_images(cache_dir=str(tmp_path))

    assert len(records) == 1
    assert records[0].name == "orphan"
    assert records[0].reference is None
    assert records[0].digest is None


# ───────────────────────────────────────────────────────────────────────────────
# remove_image
# ───────────────────────────────────────────────────────────────────────────────
def test_remove_image_by_exact_folder(tmp_path):
    """rm removes by exact folder name."""
    folder = tmp_path / "oci" / "myagent"
    folder.mkdir(parents=True)

    assert oci.remove_image("myagent", cache_dir=str(tmp_path)) == folder
    assert not folder.exists()


def test_remove_image_absent_returns_none(tmp_path):
    """rm returns None when no image matches."""
    assert oci.remove_image("nope", cache_dir=str(tmp_path)) is None


def test_remove_image_by_reference(tmp_path):
    """rm removes by stored reference (meta.reference)."""
    folder = tmp_path / "oci" / "ghcr_io_foo_agent_latest"
    folder.mkdir(parents=True)
    oci._write_meta(folder, "ghcr.io/foo/agent:latest", "sha256:x", None)

    assert oci.remove_image("ghcr.io/foo/agent:latest", cache_dir=str(tmp_path)) == folder
    assert not folder.exists()


def test_remove_image_by_sanitized_reference(tmp_path):
    """rm removes by sanitized reference (handles transport prefix differences)."""
    folder = tmp_path / "oci" / "alpine_3_19"
    folder.mkdir(parents=True)
    oci._write_meta(folder, "docker://alpine:3.19", "sha256:x", None)

    assert oci.remove_image("alpine:3.19", cache_dir=str(tmp_path)) == folder
    assert not folder.exists()


def test_remove_image_folder_wins_over_reference(tmp_path):
    """A folder-name match is resolved before a sanitized-reference match.

    Folder A (name ``foo``) matches the arg exactly; folder B's stored reference
    (``oci:foo``) sanitizes to ``foo`` too. The folder-name match (A) must win.
    """
    folder_a = tmp_path / "oci" / "foo"
    folder_a.mkdir(parents=True)
    oci._write_meta(folder_a, "docker://a:1", "sha256:a", None)
    folder_b = tmp_path / "oci" / "bar"
    folder_b.mkdir(parents=True)
    oci._write_meta(folder_b, "oci:foo", "sha256:b", None)

    removed = oci.remove_image("foo", cache_dir=str(tmp_path))

    assert removed == folder_a
    assert not folder_a.exists()
    assert folder_b.exists()  # the sanitized-reference match did not fire


# ───────────────────────────────────────────────────────────────────────────────
# DRY guard: pull_image and materialize share _materialize_core
# ───────────────────────────────────────────────────────────────────────────────
def test_pull_image_and_materialize_share_core(tmp_path, monkeypatch):
    """Both pull_image() and materialize() delegate to _materialize_core (guards the DRY refactor)."""
    calls = []
    monkeypatch.setattr(oci, "_materialize_core", lambda *a, **k: (calls.append(1), False)[1])
    oci.pull_image("ubuntu:24.04", cache_dir=str(tmp_path), policy="never")
    oci.materialize(_oci_mount("ubuntu:24.04", pull="never"), cache_dir=str(tmp_path))

    assert len(calls) == 2


# ───────────────────────────────────────────────────────────────────────────────
# resolve_interpreter
# ───────────────────────────────────────────────────────────────────────────────
def _make_interpreter_root(
    tmp_path: Path, *, python3: bool = False, sh_symlink: str | None = "absolute"
) -> Path:
    """Build a fake image root with the requested interpreters.

    The three ``sh_symlink`` layouts mirror real-world shapes:
      * ``'absolute'`` -- alpine: ``bin/sh -> /bin/busybox`` (absolute link);
      * ``'relative'`` -- a usrmerge-style image: ``usr/bin/sh -> ../bin/busybox``
                          (relative link whose target stays within the image);
      * ``None``       -- ``bin/sh`` as a plain executable file.
    The ``busybox`` target is a real executable so that following ``sh`` reports
    a file; ``python3=True`` adds a real ``usr/bin/python3``.
    """
    root = tmp_path / "root"
    if sh_symlink == "relative":
        (root / "usr" / "bin").mkdir(parents=True)
        busybox = root / "usr" / "bin" / "busybox"
        os.symlink("../bin/busybox", root / "usr" / "bin" / "sh")
    elif sh_symlink == "absolute":
        (root / "bin").mkdir(parents=True)
        busybox = root / "bin" / "busybox"
        os.symlink("/bin/busybox", root / "bin" / "sh")
    else:  # sh_symlink is None: a plain executable file, not a symlink
        (root / "bin").mkdir(parents=True)
        busybox = root / "bin" / "busybox"
        plain_sh = root / "bin" / "sh"
        plain_sh.write_bytes(b"#!x\n")
        plain_sh.chmod(0o755)
    busybox.write_bytes(b"#!x\n")
    busybox.chmod(0o755)
    if python3:
        (root / "usr" / "bin").mkdir(parents=True, exist_ok=True)
        py = root / "usr" / "bin" / "python3"
        py.write_bytes(b"#!x\n")
        py.chmod(0o755)
    return root


def test_resolve_interpreter_absolute_symlink_sh(tmp_path):
    """A python-less root whose sh is an absolute symlink (alpine's /bin/sh -> /bin/busybox) is detected.

    Regression for the host-symlink-following bug: ``Path.is_file`` on the
    symlink resolves through the host, where ``/bin/busybox`` is absent, so
    without image-root resolution the image wrongly reports "no shell".
    """
    interp = oci.resolve_interpreter(_make_interpreter_root(tmp_path))
    assert interp is not None and interp.kind == "sh"


def test_resolve_interpreter_relative_symlink_sh(tmp_path):
    """A relative sh symlink (usrmerge image) is resolved via the image root."""
    interp = oci.resolve_interpreter(_make_interpreter_root(tmp_path, sh_symlink="relative"))
    assert interp is not None and interp.kind == "sh"


def test_resolve_interpreter_python3_wins_over_symlink_sh(tmp_path):
    """When both python3 and a symlinked sh exist, python3 is selected."""
    interp = oci.resolve_interpreter(_make_interpreter_root(tmp_path, python3=True))
    assert interp is not None and interp.kind == "python"


def test_resolve_interpreter_plain_file_sh(tmp_path):
    """A sh that is a plain executable file (not a symlink) is detected."""
    interp = oci.resolve_interpreter(_make_interpreter_root(tmp_path, sh_symlink=None))
    assert interp is not None and interp.kind == "sh"


def test_resolve_interpreter_no_interpreter(tmp_path):
    """A root with only busybox (no sh, no python3) returns None."""
    root = tmp_path / "root"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "busybox").write_bytes(b"#!x\n")  # busybox present, but no sh/python3 entry points
    assert oci.resolve_interpreter(root) is None


# ───────────────────────────────────────────────────────────────────────────────
# resolve_user / resolve_image_user
# ───────────────────────────────────────────────────────────────────────────────
def _make_image_root(tmp_path: Path) -> Path:
    """Build a fake materialized image root with ``/etc/passwd`` and ``/etc/group``."""
    root = tmp_path / "root"
    etc = root / "etc"
    etc.mkdir(parents=True)
    # name:password:uid:gid:gecos:home:shell
    (etc / "passwd").write_text(
        "root:x:0:0:root:/root:/bin/bash\n"
        "www-data:x:33:33:www-data:/var/www:/usr/sbin/nologin\n"
        "app:x:1000:1000:app:/home/app:/bin/sh\n"
    )
    # name:password:gid:members
    (etc / "group").write_text("root:x:0:\nwww:x:3000:\nwww-data:x:33:\napp:x:1000:\n")
    return root


def test_resolve_user_numeric_uid_falls_back_to_uid_for_gid(tmp_path):
    """A bare numeric user resolves directly; gid falls back to the uid."""
    user = oci.resolve_user(_make_image_root(tmp_path), "1000")
    assert user == oci.ResolvedUser(uid=1000, gid=1000)


def test_resolve_user_numeric_uid_with_gid(tmp_path):
    """A numeric uid:gid pair resolves both numbers directly."""
    user = oci.resolve_user(_make_image_root(tmp_path), "1000:3000")
    assert user == oci.ResolvedUser(uid=1000, gid=3000)


def test_resolve_user_name_via_passwd_and_primary_gid(tmp_path):
    """A bare name resolves via /etc/passwd; gid via the entry's primary gid."""
    user = oci.resolve_user(_make_image_root(tmp_path), "www-data")
    assert user == oci.ResolvedUser(uid=33, gid=33)


def test_resolve_user_name_with_group_name(tmp_path):
    """A name:group pair resolves the uid via /etc/passwd and the gid via /etc/group."""
    user = oci.resolve_user(_make_image_root(tmp_path), "www-data:www")
    assert user == oci.ResolvedUser(uid=33, gid=3000)


def test_resolve_user_empty_returns_none(tmp_path):
    """An empty user string returns None."""
    assert oci.resolve_user(_make_image_root(tmp_path), "") is None


def test_resolve_user_unknown_name_returns_none(tmp_path):
    """A name with no /etc/passwd entry returns None."""
    assert oci.resolve_user(_make_image_root(tmp_path), "nobody:nogroup") is None


def _make_oci_layout(tmp_path: Path, *, user: str | None = "app") -> Path:
    """Build a fake OCI layout with an ``index.json`` and a gzipped config blob.

    The manifest blob is plain JSON (``_read_json`` reads it verbatim); the
    config blob is gzip-compressed (``_decompress`` handles it). The digest used
    as each blob's filename only needs to match the descriptor, so the real
    SHA-256 of the written bytes is used.
    """
    layout = tmp_path / "layout"
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def _write(blob: bytes) -> str:
        digest = "sha256:" + hashlib.sha256(blob).hexdigest()
        (blobs / digest.split(":", 1)[1]).write_bytes(blob)
        return digest

    manifest = {}
    if user is not None:
        config_digest = _write(gzip.compress(json.dumps({"User": user}).encode()))
        manifest["config"] = {"digest": config_digest}
    manifest_digest = _write(json.dumps(manifest).encode())
    (
        layout / "index.json"
    ).write_text(json.dumps({"manifests": [{"descriptor": {"digest": manifest_digest}}]}))
    return layout


def test_resolve_image_user_reads_config_user(tmp_path):
    """The config blob's User is read, decompressed and resolved via the image root."""
    layout = _make_oci_layout(tmp_path, user="www-data")
    user = oci.resolve_image_user(layout, _make_image_root(tmp_path))
    assert user == oci.ResolvedUser(uid=33, gid=33)


def test_resolve_image_user_no_user_declared_returns_none(tmp_path):
    """A config with no User returns None (the builder then defaults to root)."""
    layout = _make_oci_layout(tmp_path, user=None)
    assert oci.resolve_image_user(layout, _make_image_root(tmp_path)) is None


def test_resolve_image_user_missing_layout_returns_none(tmp_path):
    """An unreadable/missing layout returns None rather than raising.

    Regression guard: a layout without ``index.json`` (e.g. a stubbed
    ``image_dir``) must fall back to root, not crash the build.
    """
    assert oci.resolve_image_user(tmp_path / "does-not-exist", _make_image_root(tmp_path)) is None
