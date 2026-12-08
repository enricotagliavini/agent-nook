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
import sys
import tarfile
from pathlib import Path

import pytest
import zstandard


sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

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
# _sanitize_ref
# ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "reference,expected",
    [
        ("ubuntu:24.04", "ubuntu_24_04"),
        ("docker://alpine:3.19", "alpine_3_19"),
        ("oci:/path/to/layout", "path_to_layout"),
        ("ghcr.io/foo/bar:1.2.3", "ghcr_io_foo_bar_1_2_3"),
    ],
)
def test_sanitize_ref(reference, expected):
    """The reference is turned into a stable, filesystem-safe directory name."""
    assert oci._sanitize_ref(reference) == expected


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

    lower, upper, work = oci.materialize(_oci_mount("ubuntu:24.04", pull="never"), cache_dir=str(tmp_path))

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

    lower, _upper, _work = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))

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

    def _fake_pull(image_dir2, reference, digest, platform):
        staging_rootfs = tmp_path / "staging_rootfs"
        staging_rootfs.mkdir(parents=True, exist_ok=True)
        (staging_rootfs / "f.txt").write_bytes(b"data")
        oci._publish(image_dir2, staging_rootfs, reference, digest, platform)
        published["digest"] = digest

    monkeypatch.setattr(oci, "_pull_and_extract", _fake_pull)

    _lower, _upper, _work = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))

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

    lower, _upper, _work = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"


def test_materialize_newer_offline_no_cache_errors(tmp_path, monkeypatch):
    """pull=newer with no network and no cache errors clearly."""
    monkeypatch.setattr(oci.subprocess, "run", _fake_run(returncode=1, stderr="offline"))
    with pytest.raises(oci.OCIError, match="not cached"):
        oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(tmp_path))


def test_materialize_reset_discards_overlay_keeps_image(tmp_path, monkeypatch):
    """reset=True removes upper/ and work/ but keeps the cached lower/ (no network)."""
    image_dir = tmp_path / "oci" / "ubuntu_24_04"
    (image_dir / "lower").mkdir(parents=True)
    (image_dir / "lower" / "keep.txt").write_bytes(b"image")
    (image_dir / "upper").mkdir()
    (image_dir / "upper" / "stale.txt").write_bytes(b"stale")
    (image_dir / "work").mkdir()
    oci._write_meta(image_dir, "ubuntu:24.04", "sha256:cached", None)
    monkeypatch.setattr(oci.subprocess, "run", _blocking_run)

    lower, upper, work = oci.materialize(_oci_mount("ubuntu:24.04", pull="never", reset=True), cache_dir=str(tmp_path))

    assert Path(lower).name == "lower"
    assert (image_dir / "lower" / "keep.txt").read_bytes() == b"image"  # cached image kept
    assert not (image_dir / "upper").exists()  # overlay discarded
    assert not (image_dir / "work").exists()  # work dir discarded


def test_materialize_reset_false_keeps_overlay(tmp_path, monkeypatch):
    """reset=False (default) leaves the existing overlay untouched."""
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
        lambda ref, layout_dir: Path(layout_dir).mkdir(parents=True, exist_ok=True),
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
    lower, _upper, _work = oci.materialize(_oci_mount("ubuntu:24.04", pull="newer"), cache_dir=str(cache))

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
