"""OCI image materialization for sandbox root mounts.

An ``oci`` mount uses an OCI image as the read-only lower layer of an overlay,
with a writable overlay on top, so the sandbox root is a *materialized* image
while the original image is never modified. This module performs that
materialization:

1. **Resolve** the image's manifest digest (``skopeo inspect``).
2. **Pull** the image to a transient OCI layout on disk (``skopeo copy``).
3. **Extract** every layer, bottom-to-top, into a single merged rootfs,
   processing ``.wh.*`` whiteouts as explicit deletes and allowing absolute
   symlink targets.
4. **Publish** the merged rootfs atomically as the persistent ``lower/`` layer,
   discarding the old writable ``upper/`` and writing ``meta.json``.

Storage (real disk under ``$XDG_CACHE_HOME/agent-nook``, never tmpfs):

.. code-block:: text

    <cache>/oci/<sanitized-ref>/
        lower/                # merged rootfs (published, read-only lower)
        upper/                # writable overlay upper (persistent snapshot)
        work/                 # overlay work dir (same fs as upper)
        meta.json             # {reference, manifest_digest, platform, updated_at}
    <cache>/.staging/<uuid>/
        layout/               # skopeo OCI layout (transient)
        rootfs/               # merged rootfs being built (transient)

The transient ``.staging/<uuid>/`` tree is deleted before publish and again on
Ctrl+C / exit (signal + atexit handlers), so a killed run never leaves staging
or a half-published ``lower.bak-<ts>`` behind. The periodic :func:`sweep` is a
backstop for anything a handler misses.

This module runs in the executor (``Mount.build`` -> ``config.py``), after the
mount has been validated, and returns ``(lower, upper, work, image_dir)`` host
paths for the caller to emit as bwrap ``--overlay-src`` / ``--overlay`` args.
The fourth element, ``image_dir``, is the persistent OCI layout directory and is
used by the builder to read the image's own config (for the declared USER).
"""

from __future__ import annotations

import atexit
import gzip
import io
import json
import os
import shutil
import signal
import subprocess
import tarfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from agent_nook.config.config import Mount


__all__ = [
    "DigestLookupError",
    "ImageRecord",
    "Interpreter",
    "OCIError",
    "PullResult",
    "ResolvedUser",
    "cleanup",
    "extract_merged",
    "list_images",
    "materialize",
    "pull_image",
    "remove_image",
    "resolve_digest",
    "resolve_image_user",
    "resolve_interpreter",
    "sweep",
]

_logger = None  # resolved lazily in _log() to avoid importing the logger at module load

# In-progress staging trees, tracked so a Ctrl+C / exit can remove them.
_STAGING_DIRS: set[str] = set()
_CLEANUP_REGISTERED = False

# skopeo media types we know how to decompress; anything else is treated as an
# already-decompressed (plain tar) layer.
_GZIP_SUFFIXES = ("+gzip", ".gz", "/tar.gzip", ".gzip")
_ZSTD_SUFFIXES = ("+zstd", ".zstd", "/tar.zstd")


class OCIError(RuntimeError):
    """Raised when an OCI image cannot be materialized (pull, extract, publish)."""


class DigestLookupError(RuntimeError):
    """Raised when the image manifest digest cannot be resolved (e.g. offline)."""


@dataclass(frozen=True)
class ImageRecord:
    """A single row of :func:`list_images`: an image's folder name and meta fields.

    ``reference`` (and the meta fields it implies) are ``None`` for an orphaned
    folder — one that exists but has no valid ``meta.json`` (e.g. a killed run
    before publish) — so it can still be listed and removed.
    """

    name: str
    reference: str | None
    digest: str | None
    platform: str | None
    updated_at: str | None


@dataclass(frozen=True)
class PullResult:
    """The outcome of :func:`pull_image`: where it landed and what it did.

    ``action`` is ``"pulled"`` when a new image was fetched/extracted, or
    ``"up-to-date"`` when the cached copy was reused (unchanged digest, an
    explicit ``never`` hit, or an offline-with-cache fallback).
    """

    image_dir: str
    reference: str
    digest: str | None
    action: str


# ───────────────────────────────────────────────────────────────────────────────
# Logging (lazy, to keep this module importable without the logging stack)
# ───────────────────────────────────────────────────────────────────────────────
def _log():
    """Return the ``agent_nook.sandbox.oci`` logger, creating it on first use."""
    global _logger
    if _logger is None:
        from agent_nook.utils.logger import main_logger

        _logger = main_logger(__name__)
    return _logger


# ───────────────────────────────────────────────────────────────────────────────
# Cache layout
# ───────────────────────────────────────────────────────────────────────────────
def _cache_dir(cache_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the OCI cache root.

    ``$XDG_CACHE_HOME/agent-nook`` when ``XDG_CACHE_HOME`` is set, else
    ``$HOME/.cache/agent-nook``. Tests pass an explicit ``cache_dir`` (often a
    tmpfs) to stay isolated.
    """
    if cache_dir is not None:
        return Path(cache_dir)
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
    return base / "agent-nook"


def _sanitize_name(name: str) -> str:
    """Turn a reference or user-supplied name into a filesystem-safe directory name.

    Replaces anything that is not ``[A-Za-z0-9._-]`` with ``_``, collapsing
    repeats so the result is a stable, collision-free directory name. Dots are
    replaced too (not just stripped): this avoids ``.``/``..`` directory names
    and keeps the result uniform, at the cost of the negligible
    ``foo.bar`` / ``foo_bar`` collision.
    """
    sanitized = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in name)
    while "__" in sanitized:
        sanitized = sanitized.replace("__", "_")
    sanitized = sanitized.strip("_")
    return sanitized or "image"


def _sanitize_ref(reference: str) -> str:
    """Turn an OCI reference into a filesystem-safe directory name.

    Strips the transport prefix (``docker://``, ``oci:``, ``file:``) and, for
    docker-style references, the registry host (the first ``/``-separated
    component) — so ``docker://registry.fedoraproject.org/fedora:45`` becomes
    ``fedora_45`` rather than ``registry_fedoraproject_org_fedora_45``. Then
    applies the same fs-safety transform as :func:`_sanitize_name`.
    """
    ref = reference
    is_docker = True
    for prefix in ("docker://", "oci:", "file:"):
        if ref.startswith(prefix):
            ref = ref[len(prefix) :]
            is_docker = prefix == "docker://"
            break
    if is_docker and "/" in ref:
        ref = ref.split("/", 1)[1]
    return _sanitize_name(ref)


def _ref_identity(reference: str) -> str:
    """Normalize a reference for identity comparison (strip the transport prefix).

    ``docker://registry.example.com/foo:1`` and ``registry.example.com/foo:1``
    are the same image, so the transport prefix is removed before comparing.
    This is how :func:`_enforce_no_conflict` tells a same-image re-pull (an
    allowed update) apart from a pull of a different image into an occupied
    folder.
    """
    ref = reference
    for prefix in ("docker://", "oci:", "file:"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


def _image_dir(cache: Path, reference: str) -> Path:
    """Return the per-image cache directory ``<cache>/oci/<sanitized-ref>``."""
    return cache / "oci" / _sanitize_ref(reference)


def _resolve_image_target(
    cache: Path, target: str, *, name: str | None = None
) -> tuple[str, Path, str | None]:
    """Resolve a ``--oci-image`` / ``rm`` / ``image pull`` target to
    ``(reference, image_dir, platform)``.

    When ``name`` is given, the image lives in ``<cache>/oci/<sanitized-name>``;
    that folder must be empty or already hold *this* image (an update) — pulling
    a different image into it is rejected (see :func:`_enforce_no_conflict`).

    Otherwise name-first: if ``<cache>/oci/<target>`` already exists as an image
    folder, return the image's **stored** ``meta.reference`` (the real registry
    URI — a bare folder name is not a valid registry reference, so the digest
    check must run against it), that folder, and the stored platform.
    ``stored_reference`` falls back to ``target`` when the folder has no usable
    meta. Otherwise treat ``target`` as a URI and return ``(target,
    <cache>/oci/<sanitized-target>, None)``.
    """
    if name:
        image_dir = cache / "oci" / _sanitize_name(name)
        _enforce_no_conflict(image_dir, target, _sanitize_name(name))
        meta = _read_meta(image_dir)
        return target, image_dir, (meta or {}).get("platform")
    folder = cache / "oci" / target
    if folder.is_dir():
        meta = _read_meta(folder)
        reference = (meta or {}).get("reference") or target
        platform = (meta or {}).get("platform")
        return reference, folder, platform
    return target, _image_dir(cache, target), None


def _staging_dir(cache: Path) -> Path:
    """Return the transient staging root ``<cache>/.staging``."""
    return cache / ".staging"


def _meta_path(image_dir: Path) -> Path:
    """Return the path to an image's ``meta.json``."""
    return image_dir / "meta.json"


def _read_meta(image_dir: Path) -> dict | None:
    """Return the image's ``meta.json`` as a dict, or ``None`` if absent/invalid."""
    try:
        data = json.loads(Path(image_dir / "meta.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_meta(image_dir: Path, reference: str, digest: str, platform: str | None) -> None:
    """Write the image's ``meta.json`` (reference, digest, platform, updated_at)."""
    image_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "reference": reference,
        "manifest_digest": digest,
        "platform": platform,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    Path(image_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")


def _enforce_no_conflict(image_dir: Path, reference: str, name: str) -> None:
    """Raise :class:`OCIError` if ``image_dir`` already holds a *different* image.

    A matching re-pull (stored reference equals ``reference`` after stripping
    the transport prefix) is an allowed update; a pull into a folder owned by
    another image is rejected with a clean message pointing at
    ``agent-nook image rm``. An empty/orphan folder (no usable ``meta.json``)
    is safe to overwrite.
    """
    meta = _read_meta(image_dir)
    if meta is None:
        return
    stored = meta.get("reference")
    if stored is not None and _ref_identity(stored) == _ref_identity(reference):
        return
    raise OCIError(
        f"an image named {name!r} already exists"
        + (f" (from {stored!r})" if stored else "")
        + "; pull the same image again to update it, or remove it first "
        f"with 'agent-nook image rm {name}'"
    )


# ───────────────────────────────────────────────────────────────────────────────
# Digest resolution (skopeo)
# ───────────────────────────────────────────────────────────────────────────────
def _skopeo_source(reference: str) -> str:
    """Return ``reference`` prefixed with ``docker://`` when it lacks a transport.

    skopeo accepts ``docker://alpine:3.19``, ``oci:/path`` and ``file:/path``;
    a bare ``alpine:3.19`` is treated as a Docker registry reference.
    """
    if reference.startswith(("docker://", "oci:", "file:")):
        return reference
    return f"docker://{reference}"


def _resolve_digest(reference: str, platform: str | None = None) -> str:
    """Return the resolved manifest digest via ``skopeo inspect``.

    Raises:
        DigestLookupError: If skopeo is missing, exits non-zero, or returns no
            digest (e.g. no network for a ``docker://`` reference).
    """
    cmd = ["skopeo", "inspect", "--format", "{{.Digest}}", _skopeo_source(reference)]
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=120)
    except FileNotFoundError as exc:
        raise DigestLookupError("skopeo binary not found; install it (see README)") from exc
    if proc.returncode != 0:
        raise DigestLookupError(f"skopeo inspect failed: {proc.stderr.strip() or proc.stdout.strip()}")
    digest = proc.stdout.strip()
    if not digest:
        raise DigestLookupError("skopeo inspect returned no digest")
    return digest


def resolve_digest(reference: str, platform: str | None = None, cache_dir: str | None = None) -> str:
    """Resolve an image's manifest digest, falling back to the cache when offline.

    Args:
        reference: The OCI reference (e.g. ``"ubuntu:24.04"`` or
            ``"docker://alpine:3.19"``).
        platform: Optional ``os/arch`` selector; unused for the digest (which
            is the top-level manifest digest), kept for API symmetry.
        cache_dir: Optional cache root; when set and the network lookup fails,
            a cached ``meta.json`` digest is returned instead of raising.

    Returns:
        The resolved manifest digest (e.g. ``"sha256:..."``).

    Raises:
        DigestLookupError: If skopeo cannot resolve the digest and no cached
            digest is available.
    """
    try:
        return _resolve_digest(reference, platform)
    except DigestLookupError as exc:
        if cache_dir is not None:
            cached = _read_meta(_image_dir(_cache_dir(cache_dir), reference))
            if cached is not None and cached.get("manifest_digest"):
                _log().warning("skopeo unavailable (%s); using cached digest", exc)
                return cached["manifest_digest"]
        raise


# ───────────────────────────────────────────────────────────────────────────────
# Layout / blob reading
# ───────────────────────────────────────────────────────────────────────────────
def _blob_path(layout_dir: Path, digest: str) -> Path:
    """Return the path to a blob named ``sha256:<hex>`` in an OCI layout.

    skopeo stores blobs under ``blobs/sha256/<hex>``; the ``blobs/<full-digest>``
    layout is handled as a fallback.
    """
    hexdigest = digest.split(":", 1)[1] if ":" in digest else digest
    candidate = layout_dir / "blobs" / "sha256" / hexdigest
    if candidate.exists():
        return candidate
    alt = layout_dir / "blobs" / digest
    if alt.exists():
        return alt
    return candidate


def _read_json(path: Path) -> dict:
    """Read and parse a JSON file."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _pick_manifest_descriptor(index: dict, platform: str | None) -> dict:
    """Return the manifest descriptor matching ``platform`` (or the first one)."""
    manifests = index.get("manifests", [])
    if not manifests:
        raise OCIError("OCI layout index.json has no manifests")
    if platform:
        for entry in manifests:
            desc = entry.get("descriptor", entry)
            mplatform = entry.get("platform", {})
            if mplatform.get("os") and mplatform.get("architecture"):
                if f"{mplatform['os']}/{mplatform['architecture']}" == platform:
                    return desc
    return manifests[0].get("descriptor", manifests[0])


def _read_manifest(layout_dir: Path, platform: str | None) -> dict:
    """Return the platform-matched image manifest from an OCI layout."""
    index = _read_json(layout_dir / "index.json")
    descriptor = _pick_manifest_descriptor(index, platform)
    digest = descriptor.get("digest")
    if not digest:
        raise OCIError("OCI manifest descriptor has no digest")
    return _read_json(_blob_path(layout_dir, digest))


def _decompress(data: bytes, media_type: str) -> bytes:
    """Decompress a layer blob to raw tar bytes, by magic bytes then media type.

    gzip (magic ``1f 8b``) via stdlib; zstd (magic ``5d 0a 00 00``) via the
    permanent ``zstandard`` dependency. Uncompressed or unrecognized layers are
    returned as-is.
    """
    if data[:2] == b"\x1f\x8b":
        return gzip.decompress(data)
    if data[:4] == b"(\xb5\x2f\xfd":
        import zstandard

        return zstandard.ZstdDecompressor().decompress(data)
    if any(suffix in media_type for suffix in _ZSTD_SUFFIXES):
        import zstandard

        return zstandard.ZstdDecompressor().decompress(data)
    if any(suffix in media_type for suffix in _GZIP_SUFFIXES) or media_type.endswith(".gz"):
        return gzip.decompress(data)
    return data


# ───────────────────────────────────────────────────────────────────────────────
# Extraction (Python tarfile, per-layer merge with whiteouts)
# ───────────────────────────────────────────────────────────────────────────────
def _member_path(name: str | None) -> str | None:
    """Normalize a tar member name: strip a leading ``./`` prefix, reject empties."""
    if not name:
        return None
    name = name.strip()
    while name.startswith("./"):
        name = name[2:]
    return name or None


def _is_whiteout(name: str | None) -> bool:
    """Whether a member is an OCI whiteout marker.

    Two conventions coexist in the wild: the full-path form ``.wh.<name>``
    (e.g. ``.wh.dir/b``) and the per-directory form ``<dir>/.wh.<name>`` (e.g.
    ``dir/.wh.b``); opaque whiteouts are ``<dir>/.wh..wh..opq``. Both the full
    name and the basename are inspected so either convention is recognized.
    """
    if not name:
        return False
    return name.startswith(".wh.") or os.path.basename(name).startswith(".wh.")


def _collect_whiteouts(members: list[tarfile.TarInfo]) -> tuple[list[str], list[str]]:
    """Return ``(deletions, opaque_dirs)`` from a layer's member list.

    ``.wh.<name>`` (either convention) deletes ``<name>``; ``.wh..wh..opq``
    marks a directory opaque (its lower-layer siblings are hidden).
    """
    deletions: list[str] = []
    opques: list[str] = []
    for member in members:
        name = _member_path(member.name)
        if not name or not _is_whiteout(name):
            continue
        base = os.path.basename(name)
        if base == ".wh..wh..opq":
            opques.append(os.path.dirname(name) or "/")
        elif name.startswith(".wh."):
            deletions.append(name[4:])  # full-path form: .wh.<path>
        else:  # per-directory form: <dir>/.wh.<name>
            deletions.append(os.path.join(os.path.dirname(name), base[4:]))
    return deletions, opques


def _safe_extract_filter(rootfs: Path):
    """Return a ``tarfile`` filter that keeps member paths inside ``rootfs``.

    Absolute member paths and ``..`` traversal are rejected; absolute symlink
    *targets* are allowed (an OCI rootfs legitimately contains links like
    ``usr -> /usr/lib/...``). The filter inspects the member *path*, not the
    link target, so absolute targets pass through unchanged.
    """
    rootfs_real = os.path.realpath(str(rootfs))

    def _filter(tarinfo: tarfile.TarInfo, _path: str | None = None) -> tarfile.TarInfo:
        name = tarinfo.name
        if not name or name == ".":
            return tarinfo
        if os.path.isabs(name):
            raise tarfile.FilterError(f"absolute path in layer: {name}")
        abs_target = os.path.realpath(os.path.join(rootfs_real, name))
        if os.path.commonpath([rootfs_real, abs_target]) != rootfs_real:
            raise tarfile.FilterError(f"path escapes rootfs: {name}")
        return tarinfo

    return _filter


def _remove_path(path: Path) -> None:
    """Remove a file, symlink, or directory (chmod-ing 000-mode dirs first)."""
    try:
        p = Path(path)
        if p.is_dir() and not p.is_symlink():
            _chmod_remove(str(p))
        else:
            p.unlink(missing_ok=True)
    except OSError as exc:  # pragma: no cover - best-effort cleanup
        _log().debug("failed to remove %s: %s", path, exc)


def _remove_dir_contents(dirpath: Path) -> None:
    """Remove every entry inside ``dirpath`` (used for opaque whiteouts)."""
    try:
        entries = list(os.scandir(dirpath))
    except OSError:
        return
    for entry in entries:
        _remove_path(Path(entry.path))


def _chmod_remove(dirpath: str | Path) -> None:
    """Recursively remove ``dirpath``, chmod-ing each directory to ``0o700`` first.

    Overlayfs creates internal overlay work subdirectories with mode ``000``
    (no read/write/execute), which ``shutil.rmtree`` cannot traverse and would
    silently stop at. chmod-ing each directory to ``0o700`` before descending
    lets the removal traverse everything.
    """
    try:
        os.chmod(dirpath, 0o700)
    except OSError:
        return
    try:
        entries = list(os.scandir(dirpath))
    except OSError:
        return
    for entry in entries:
        _chmod_remove(Path(entry.path))
    shutil.rmtree(dirpath, ignore_errors=True)


def extract_merged(layout_dir: Path, rootfs_dir: Path, platform: str | None = None) -> None:
    """Merge an OCI layout's layers into a single rootfs at ``rootfs_dir``.

    Layers are applied bottom-to-top (as listed in the manifest). Each layer is
    decompressed (gzip/zstd/plain) and extracted with:

    - explicit ``.wh.*`` whiteout handling (deletes + opaque hides), so
      cross-layer deletions are visible through the merged rootfs;
    - a path-guarding filter that allows absolute symlink targets but rejects
      member paths that escape ``rootfs_dir``.

    Args:
        layout_dir: Path to a skopeo OCI layout (``index.json`` + ``blobs/``).
        rootfs_dir: Destination directory (created if missing).
        platform: Optional ``os/arch`` selector for multi-arch layouts.
    """
    layout_dir = Path(layout_dir)
    rootfs_dir = Path(rootfs_dir)
    rootfs_dir.mkdir(parents=True, exist_ok=True)

    manifest = _read_manifest(layout_dir, platform)
    layers = manifest.get("layers", [])
    if not layers:
        raise OCIError("OCI manifest has no layers")

    for layer in layers:
        digest = layer.get("digest")
        media_type = layer.get("mediaType", "")
        if not digest:
            raise OCIError(f"layer descriptor missing digest: {layer!r}")
        data = _decompress(_blob_path(layout_dir, digest).read_bytes(), media_type)
        _extract_layer(io.BytesIO(data), rootfs_dir)


def _extract_layer(stream: io.BytesIO, rootfs_dir: Path) -> None:
    """Extract one decompressed layer tar into ``rootfs_dir`` with whiteouts."""
    with tarfile.open(fileobj=stream, mode="r") as tar:
        members = tar.getmembers()
        deletions, opques = _collect_whiteouts(members)
        _apply_whiteouts(rootfs_dir, deletions, opques)
        to_extract: list[tarfile.TarInfo] = []
        for member in members:
            name = _member_path(member.name)
            if not name or _is_whiteout(name):
                continue
            member.name = name  # type: ignore[assignment]
            to_extract.append(member)
        tar.extractall(members=to_extract, path=rootfs_dir, filter=_safe_extract_filter(rootfs_dir))


def _apply_whiteouts(rootfs_dir: Path, deletions: list[str], opques: list[str]) -> None:
    """Apply a layer's whiteouts: deletes first, then opaque hides siblings."""
    for rel in deletions:
        _remove_path(rootfs_dir / rel)
    for opq in opques:
        _remove_dir_contents(rootfs_dir / opq)


# ───────────────────────────────────────────────────────────────────────────────
# Pull / publish
# ───────────────────────────────────────────────────────────────────────────────
def _pull_to_layout(reference: str, layout_dir: Path, quiet: bool = True) -> None:
    """Pull ``reference`` into an OCI layout at ``layout_dir`` via ``skopeo copy``.

    Args:
        quiet: When True (the default), pass skopeo's ``--quiet`` and capture
            its output, keeping the pull silent. When False, omit ``--quiet``
            and inherit the parent's stdio so skopeo's per-blob progress report
            streams live to the terminal.
    """
    layout_dir = Path(layout_dir)
    layout_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["skopeo", "copy", _skopeo_source(reference), f"oci:{layout_dir}"]
    if quiet:
        cmd.append("--quiet")
    try:
        if quiet:
            proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=600)
        else:
            # Inherit stdio so skopeo renders its live per-blob progress report.
            proc = subprocess.run(cmd, check=False, timeout=600)
    except FileNotFoundError as exc:
        raise OCIError("skopeo binary not found; install it (see README)") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() if (quiet and proc.stderr) else f"exit code {proc.returncode}"
        raise OCIError(f"skopeo copy failed: {detail}")


def _publish(image_dir: Path, staging_rootfs: Path, reference: str, digest: str, platform: str | None) -> None:
    """Atomically publish ``staging_rootfs`` as ``lower/``, discarding the old upper.

    Renames the old ``lower/`` to ``lower.bak-<ts>`` and the staging rootfs to
    ``lower/`` (atomic within the cache filesystem), discards the stale persistent
    ``upper/`` (written against the old layers), creates a fresh empty ``upper/``
    and ``work/``, writes ``meta.json``, then removes the ``.bak`` backup.
    """
    image_dir = Path(image_dir)
    image_dir.mkdir(parents=True, exist_ok=True)
    lower = image_dir / "lower"
    upper = image_dir / "upper"
    work = image_dir / "work"

    # Swap the staging rootfs into lower/. If an old lower exists, preserve it
    # as a timestamped backup (removed on success); a first-ever publish has no
    # old lower to back up. os.rename is atomic within the cache filesystem.
    backup: Path | None = None
    if lower.exists():
        backup = image_dir / f"lower.bak-{int(time.time())}"
        os.rename(lower, backup)
    os.rename(Path(staging_rootfs), lower)
    _chmod_remove(str(upper))
    upper.mkdir(parents=True, exist_ok=True)
    _chmod_remove(str(work))
    work.mkdir(parents=True, exist_ok=True)
    _write_meta(image_dir, reference, digest, platform)
    if backup is not None:
        _chmod_remove(str(backup))


# ───────────────────────────────────────────────────────────────────────────────
# Staging cleanup (Ctrl+C / exit safety)
# ───────────────────────────────────────────────────────────────────────────────
def _register_staging(staging_dir: Path) -> None:
    """Track a staging tree so the atexit/signal handler can remove it."""
    _STAGING_DIRS.add(str(staging_dir))
    _ensure_cleanup_handlers()


def _unregister_staging(staging_dir: Path) -> None:
    """Stop tracking a staging tree once it has been published/removed."""
    _STAGING_DIRS.discard(str(staging_dir))


def _ensure_cleanup_handlers() -> None:
    """Register SIGINT/SIGTERM + atexit cleanup handlers (once)."""
    global _CLEANUP_REGISTERED
    if _CLEANUP_REGISTERED:
        return
    _CLEANUP_REGISTERED = True

    def _on_signal(signum, _frame):
        _log().debug("received signal %s; cleaning up in-progress OCI staging", signum)
        _cleanup_staging()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    atexit.register(_cleanup_staging)


def _cleanup_staging() -> None:
    """Remove every tracked in-progress staging tree (best-effort)."""
    for dirpath in list(_STAGING_DIRS):
        _chmod_remove(dirpath)
    _STAGING_DIRS.clear()


# ───────────────────────────────────────────────────────────────────────────────
# Public API
# ───────────────────────────────────────────────────────────────────────────────
def _reset_oci_state(image_dir: Path) -> None:
    """Discard an image's persistent overlay, keeping the cached image.

    Removes ``upper/`` and ``work/`` (the accumulated writable overlay) while
    leaving ``lower/`` (the cached image) intact, then recreates fresh, empty
    ``upper/`` and ``work/`` so the next run remounts a clean overlay and starts
    fresh — exactly like launching a container. The recreated dirs are empty
    (no writes carry over), matching the documented "start clean from the
    already-cached image without re-pulling or re-extracting". A no-op when
    neither path exists.
    """
    changed = False
    for name in ("upper", "work"):
        target = image_dir / name
        if target.exists():
            _chmod_remove(target)
            target.mkdir(parents=True, exist_ok=True)
            changed = True
    if changed:
        _log().debug("reset oci overlay for %s (kept cached image)", image_dir)


def materialize(
    mount: Mount,
    cache_dir: str | None = None,
    pull: str | None = None,
    reset: bool | None = None,
    quiet: bool = True,
) -> tuple[str, str, str]:
    """Materialize an OCI mount's image and return ``(lower, upper, work)`` paths.

    This is a thin Mount-facing wrapper: it resolves the image target
    (name-first, so ``run --oci-image <name>`` reuses a pulled image by rewriting
    the folder name to its stored URI for the digest check; a ``name`` on the
    mount fixes the cached folder instead of inferring it from ``image``), then
    delegates the policy-aware pull/extract to :func:`_materialize_core`.

    Policy-aware (podman ``--pull`` style); see :func:`_materialize_core` for the
    per-policy semantics. ``never`` (default): never contact the registry; error
    if uncached. ``newer``: pull only when the digest changed or the image is
    uncached; warn and reuse on a network failure with a cache.

    Args:
        mount: The validated ``oci`` :class:`~agent_nook.config.config.Mount`.
        cache_dir: Optional cache root (defaults to ``$XDG_CACHE_HOME/agent-nook``).
        pull: Optional override for ``mount.pull``.
        reset: Optional override for ``mount.reset``. When None, the mount's
            ``reset`` value is used (which defaults to ``True`` — wipe the
            overlay). When True, discard the image's persistent overlay
            (``upper/`` and ``work/``) before applying the pull policy, keeping
            the cached image (``lower/``); the next run then starts clean from
            the already-cached image without re-pulling or re-extracting. A
            no-op when the image is not cached (``lower/`` absent).
        quiet: When True (the default), keep the pull silent (skopeo ``--quiet``
            with captured output). When False, let skopeo stream its per-blob
            progress report to the terminal.

    Returns:
        A ``(lower, upper, work, image_dir)`` tuple of absolute host paths for
        the bwrap ``--overlay-src`` / ``--overlay`` args. The fourth element,
        ``image_dir``, is the persistent OCI layout directory; the builder uses
        it to read the image's own config (its declared USER).

    Raises:
        OCIError: If the image cannot be pulled, extracted, or published, or if
            ``never`` is requested for an uncached image, or if a ``name`` is
            set and the cached folder already holds a different image.
        DigestLookupError: If ``newer`` is requested, the network is down, and
            no cached digest exists.
    """
    cache = _cache_dir(cache_dir)
    reference, image_dir, stored_platform = _resolve_image_target(cache, mount.image, name=mount.name)
    # A named-image reuse (folder exists) was materialized against the stored
    # platform; a URI target uses the mount's requested platform.
    platform = stored_platform if stored_platform is not None else mount.platform
    policy = mount.pull if pull is None else pull
    if policy is None:
        policy = "never"
    reset_val = mount.reset if reset is None else reset
    _materialize_core(reference, image_dir, policy=policy, platform=platform, reset=reset_val, quiet=quiet)
    return (
        str(image_dir / "lower"),
        str(image_dir / "upper"),
        str(image_dir / "work"),
        str(image_dir),
    )


def _container_realpath(root: Path, rel: str) -> str:
    """Resolve ``root/rel`` using the image's own view of symlinks.

    Symlinks are walked the way the kernel does when it resolves an exec path
    inside the image: an absolute target means the image's ``/usr/bin``, not
    the host's (so ``/bin`` -> ``/usr/bin`` and ``/usr/bin`` collapse to the
    same path), and a relative target is resolved against the symlink's own
    directory rather than the image root. Resolving relative links against
    ``root`` would let them point above the image onto the host, which is what
    made a relative ``sh`` symlink (e.g. ``usr/bin/sh -> ../bin/busybox``)
    resolve to a nonexistent path and wrongly report "no interpreter".
    """
    current = root / rel
    seen: set[str] = set()
    while current.is_symlink():
        target = os.readlink(str(current))
        # Absolute targets anchor at the image root; relative targets anchor at
        # the symlink's own directory (kernel-style), so they never escape the
        # image onto the host.
        current = (root / target.lstrip("/")) if os.path.isabs(target) else current.parent / target
        key = str(current)
        if key in seen:
            break
        seen.add(key)
    return str(current)


_BIN_DIRS = ("usr/local/sbin", "usr/local/bin", "usr/sbin", "usr/bin", "sbin", "bin")

# Interpreter name checked first (the python wrapper gives finer control over
# manifest parsing); a shell is always the fallback.
_INTERPRETER_NAMES = ("python3", "sh")


@dataclass(frozen=True)
class Interpreter:
    """A sandbox entry-point interpreter found inside a materialized image.

    Attributes:
        kind: ``"python"`` or ``"sh"`` — which interpreter was detected.
        name: The executable name to invoke (``"python3"``, or ``"sh"``).
    """

    kind: str
    name: str


def resolve_interpreter(root: str | Path) -> Interpreter | None:
    """Return the best sandbox entry-point interpreter in ``root``, or None.

    Inspects the image's conventional binary directories (see ``_BIN_DIRS``)
    for a ``python3`` executable first, then a ``sh``, returning the first
    found as an :class:`Interpreter`. Returns ``None`` when neither is present.

    The ordering matters: a shell is always available as a fallback, but a
    python wrapper gives finer control over manifest parsing, so python wins.

    Args:
        root: The image root (the materialized lower layer) to inspect.

    Returns:
        An :class:`Interpreter` (``kind``/``name``) for the first interpreter
        found, or ``None`` when the image has neither ``python3`` nor ``sh``.
    """
    base = Path(root)
    for rel in _BIN_DIRS:
        for name in _INTERPRETER_NAMES:
            # Resolve the interpreter against the image's own root. A symlink
            # whose target is absolute (e.g. alpine's /bin/sh -> /bin/busybox)
            # must be walked under ``base``; following it through the HOST
            # filesystem (the default ``Path.is_file``) resolves to a path that
            # does not exist here and would wrongly report "no shell".
            exe = _container_realpath(base, f"{rel}/{name}")
            if exe and Path(exe).is_file() and os.access(exe, os.X_OK):
                return Interpreter(kind="python" if name == "python3" else "sh", name=name)
    return None


def resolve_root_path(root: str | Path) -> str:
    """Return a minimal PATH matching a materialized image's own layout.

    Includes the conventional system bin directories that exist under ``root``,
    in precedence order, deduping locations that resolve to the same directory
    (e.g. an ``usrmerge`` image where ``/bin`` is a symlink to ``/usr/bin``, or a
    directory that is missing entirely). This mirrors container runtimes, which
    set PATH from the image rather than inheriting it from the host.
    """
    candidates = _BIN_DIRS
    seen: set[str] = set()
    included: list[str] = []
    for rel in candidates:
        if not (Path(root) / rel).is_dir():
            continue
        real = _container_realpath(Path(root), rel)
        if real in seen:
            continue
        seen.add(real)
        included.append("/" + rel)
    return ":".join(included)


@dataclass(frozen=True)
class ResolvedUser:
    """A sandbox identity resolved from an image's declared ``USER``.

    Attributes:
        uid: The concrete user id.
        gid: The concrete group id. Falls back to ``uid`` when only a uid was
            declared (matching container runtime behavior).
    """

    uid: int
    gid: int


def _read_passwd_entries(root: Path) -> dict[str, tuple[str, int, int]]:
    """Return ``{name: (name, uid, gid)}`` from ``<root>/etc/passwd`` (best effort).

    Missing/malformed files yield an empty mapping (an empty image simply has no
    names to resolve against).
    """
    entries: dict[str, tuple[str, int, int]] = {}
    path = root / "etc" / "passwd"
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError, OSError):
        return entries
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 4 or not parts[2].isdigit() or not parts[3].isdigit():
            continue
        entries[parts[0]] = (parts[0], int(parts[2]), int(parts[3]))
    return entries


def _read_group_entries(root: Path) -> dict[str, int]:
    """Return ``{name: gid}`` from ``<root>/etc/group`` (best effort)."""
    entries: dict[str, int] = {}
    path = root / "etc" / "group"
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError, OSError):
        return entries
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 3 or not parts[2].isdigit():
            continue
        entries[parts[0]] = int(parts[2])
    return entries


def resolve_user(root: str | Path, user: str) -> ResolvedUser | None:
    """Resolve an image's ``config.User`` to concrete ``uid``/``gid``.

    ``user`` is the image's declared USER value: ``"www-data"``, ``"1000"``,
    ``"1000:3000"`` or ``"www-data:www"``. Names are resolved against the
    materialized image's own ``/etc/passwd`` and ``/etc/group`` (via ``root``,
    the materialized lower layer), mirroring container runtimes which resolve
    the declared user inside the image rather than on the host.

    Args:
        root: The image root (materialized lower layer) providing name
            resolution.
        user: The image's declared ``User`` value.

    Returns:
        A :class:`ResolvedUser`, or ``None`` when ``user`` is empty or its uid
        cannot be resolved to a name/number. When the gid cannot be resolved it
        falls back to the uid (the runtime default for a lone uid).
    """
    if not user:
        return None
    root = Path(root)
    parts = user.split(":")
    uid_part, gid_part = parts[0], (parts[1] if len(parts) > 1 else None)

    passwd = _read_passwd_entries(root)
    groups = _read_group_entries(root)

    # Resolve the uid: numeric ids first, then by name.
    if uid_part.isdigit():
        uid = int(uid_part)
    elif uid_part in passwd:
        uid = passwd[uid_part][1]
    else:
        uid = None

    # Resolve the gid: an explicit gid wins, else the user's primary gid, else
    # the uid itself (runtimes default a lone uid to its own gid).
    gid: int | None = None
    if gid_part is not None:
        if gid_part.isdigit():
            gid = int(gid_part)
        elif gid_part in groups:
            gid = groups[gid_part]
    elif uid_part in passwd:
        gid = passwd[uid_part][2]
    elif uid is not None:
        gid = uid

    if uid is None:
        return None
    return ResolvedUser(uid=uid, gid=gid if gid is not None else uid)


def resolve_image_user(image_dir: str | Path, root: str | Path) -> ResolvedUser | None:
    """Return an image's declared USER as concrete uid/gid, or None.

    Reads the image's own config blob (referenced by the manifest's ``config``
    descriptor) from the OCI layout at ``image_dir``, extracts
    ``config.User``, and resolves it via :func:`resolve_user` using the
    materialized image root at ``root``. The config blob is always gzipped.

    Returns ``None`` when the image declares no user (the builder then defaults
    to root, ``0:0``) or when the layout/config is unreadable. A malformed or
    unreadable config falls back to root rather than breaking the whole run.
    """
    layout = Path(image_dir)
    try:
        manifest = _read_manifest(layout, None)
    except (OSError, OCIError):
        return None
    config_desc = manifest.get("config")
    if not config_desc:
        return None
    digest = config_desc.get("digest")
    media_type = config_desc.get("mediaType", "")
    if not digest:
        return None
    blob = _blob_path(layout, digest)
    if not blob.exists():
        return None
    try:
        raw = blob.read_bytes()
        decompressed = _decompress(raw, media_type)
        config = json.loads(decompressed)
    except (OSError, EOFError, ValueError):
        return None
    user = config.get("User")
    if not user:
        return None
    return resolve_user(root, user)


def _materialize_core(
    reference: str,
    image_dir: Path,
    *,
    policy: str,
    platform: str | None = None,
    reset: bool = False,
    quiet: bool = True,
) -> bool:
    """Apply the pull policy to a cached image; return whether a pull happened.

    Policy-aware (podman ``--pull`` style):

    - ``never``: never contact the registry. Use the cached image; error if it is
      uncached.
    - ``newer``: resolve the digest (network). If unchanged, reuse the cache; if
      newer (or uncached), pull + extract + publish. On a network failure with a
      cache, warn and reuse it; with no cache, error.
    - ``always``: pull + extract + publish unconditionally (ignore the cached
      digest). Falls back to the cached image (with a warning) when offline with
      a copy, and errors only when uncached.

    ``newer`` and ``always`` share the same digest resolution and offline
    fallback; ``always`` differs only by not short-circuiting to a reuse when the
    online digest matches the cache.

    Args:
        reference: The OCI reference — a real registry URI (already rewritten to
            one by the caller when the target was a folder name).
        image_dir: The per-image cache directory.
        policy: One of ``never`` / ``newer`` / ``always``.
        platform: Optional ``os/arch`` selector.
        reset: When True, discard the persistent overlay (``upper/`` and
            ``work/``) before applying the policy, keeping the cached image
            (``lower/``). A no-op when ``lower/`` is absent. Both public callers
            resolve ``reset`` to a concrete value first (``materialize`` uses the
            mount's ``reset``, which defaults to ``True``; ``pull_image`` defaults
            to ``True``), so this parameter is only a conservative fallback.
        quiet: When True (the default), keep the pull silent (skopeo ``--quiet``
            with captured output). When False, let skopeo stream its per-blob
            progress report to the terminal.

    Returns:
        ``True`` if a pull + extract + publish happened, ``False`` if the cached
        image was reused as-is.

    Raises:
        OCIError: If the image cannot be pulled, extracted, or published, or if
            ``never`` / ``newer`` / ``always`` is requested for an uncached image
            that is offline (cannot be fetched).
        DigestLookupError: If ``newer`` is requested, the network is down, and
            no cached digest exists.
    """
    image_dir = Path(image_dir)
    lower = image_dir / "lower"

    # ``reset`` (like ``pull``) is resolved by the caller; when True, discard the
    # accumulated writes before the policy runs, starting the next run clean from
    # the cached image. A re-pull below would discard upper/ anyway, so this only
    # matters for the up-to-date path. A no-op when lower/ is absent.
    if reset and lower.exists():
        _reset_oci_state(image_dir)

    if policy is None:
        policy = "never"
    meta = _read_meta(image_dir)

    if policy == "never":
        if lower.exists() and meta is not None:
            return False
        raise OCIError(
            f"image '{reference}' is not cached and pull='never'; re-run with --pull newer (or set pull: newer) to fetch it"
        )

    # Resolve the digest, with an offline fallback to the cached digest when a
    # copy exists. Both ``newer`` and ``always`` do this; they differ only in
    # whether an online digest forces a re-pull.
    try:
        digest = _resolve_digest(reference, platform)
        online = True
    except DigestLookupError as exc:
        if meta is None:
            raise OCIError(f"no network to resolve '{reference}' and it is not cached: {exc}") from exc
        _log().warning("skopeo unavailable (%s); using cached digest", exc)
        digest = meta["manifest_digest"]
        online = False

    # Offline: nothing can be pulled, so both policies reuse the cached image.
    if not online:
        return False

    if policy == "always":
        _pull_and_extract(image_dir, reference, digest, platform, quiet=quiet)
        return True

    # policy == "newer": pull only when the digest changed, or the image is
    # uncached / has no published lower yet.
    up_to_date = meta is not None and meta.get("manifest_digest") == digest
    if up_to_date and lower.exists():
        return False

    _pull_and_extract(image_dir, reference, digest, platform, quiet=quiet)
    return True


def _pull_and_extract(image_dir: Path, reference: str, digest: str, platform: str | None, quiet: bool = True) -> None:
    """Pull to transient disk staging, extract, and publish (swap lower/)."""
    cache = image_dir.parent.parent
    staging_dir = _staging_dir(cache) / uuid.uuid4().hex
    layout_dir = staging_dir / "layout"
    rootfs_dir = staging_dir / "rootfs"
    _register_staging(staging_dir)
    try:
        _pull_to_layout(reference, layout_dir, quiet=quiet)
        extract_merged(layout_dir, rootfs_dir, platform)
        _publish(image_dir, rootfs_dir, reference, digest, platform)
    finally:
        _unregister_staging(staging_dir)
        _chmod_remove(staging_dir)


def sweep(cache_dir: str | None = None) -> None:
    """Best-effort removal of transient artifacts: ``.staging/*`` and ``lower.bak-*``.

    A backstop for staging trees or ``.bak`` backups a killed run left behind.
    """
    cache = _cache_dir(cache_dir)
    staging = _staging_dir(cache)
    if staging.is_dir():
        for entry in staging.iterdir():
            if entry.is_dir():
                _chmod_remove(entry)
    oci_dir = cache / "oci"
    if oci_dir.is_dir():
        for ref_dir in oci_dir.iterdir():
            if ref_dir.is_dir():
                for backup in ref_dir.glob("lower.bak-*"):
                    _chmod_remove(backup)


def cleanup(cache_dir: str | None = None, reference: str | None = None) -> None:
    """Remove an image's cache, or sweep transient artifacts when no reference.

    Args:
        cache_dir: Optional cache root (defaults to ``$XDG_CACHE_HOME/agent-nook``).
        reference: If given, remove that image's cache directory entirely;
            otherwise sweep transient artifacts (see :func:`sweep`).
    """
    cache = _cache_dir(cache_dir)
    if reference is None:
        sweep(cache)
        return
    image_dir = _image_dir(cache, reference)
    _chmod_remove(image_dir)


# ───────────────────────────────────────────────────────────────────────────────
# Local image store management (the `image pull` / `list` / `rm` subcommand)
# ───────────────────────────────────────────────────────────────────────────────
def pull_image(
    reference: str,
    *,
    name: str | None = None,
    policy: str = "newer",
    platform: str | None = None,
    cache_dir: str | None = None,
    reset: bool | None = None,
    quiet: bool = True,
) -> PullResult:
    """Pull or update an image in the local cache and return a :class:`PullResult`.

    Resolves the target folder: ``name`` if given (made filesystem-safe), else
    ``_sanitize_ref(reference)``. Applies the pull policy (``never`` / ``newer``
    / ``always``) via :func:`_materialize_core`, records ``meta.json`` (storing
    the original ``reference`` so the image can be identified by reference even
    when a ``--name`` was used), and returns the outcome.

    Args:
        reference: The OCI reference (e.g. ``"docker://alpine:3.19"``). Recorded
            in ``meta.json.reference``.
        name: Optional folder name (else inferred from ``reference`` as
            ``_sanitize_ref(reference)``). Made filesystem-safe.
        policy: ``never`` (use the cache, error if uncached), ``newer`` (default;
            pull only when the digest changed or the image is uncached), or
            ``always`` (always pull).
        platform: Optional ``os/arch`` selector.
        cache_dir: Optional cache root (defaults to ``$XDG_CACHE_HOME/agent-nook``).
        reset: When True, discard the persistent overlay (``upper/`` and
            ``work/``) before pulling. Defaults to wiping the overlay (fresh
            start, like a container); set False to carry the overlay over when
            pulling an up-to-date image.
        quiet: When True (the default), keep the pull silent (skopeo ``--quiet``
            with captured output). When False, let skopeo stream its per-blob
            progress report to the terminal.

    Returns:
        A :class:`PullResult` with ``action`` == ``"pulled"`` or ``"up-to-date"``.

    Raises:
        OCIError: On an invalid policy, an offline-with-uncached pull, or an
            attempt to pull a *different* image into an already-populated
            folder (the folder already holds another image). A same-image
            re-pull is an allowed update.
    """
    cache = _cache_dir(cache_dir)
    if policy not in ("never", "newer", "always"):
        raise OCIError(f"invalid pull policy: {policy!r} (expected one of never, newer, always)")
    target_name = _sanitize_name(name) if name else _sanitize_ref(reference)
    image_dir = cache / "oci" / target_name
    _enforce_no_conflict(image_dir, reference, target_name)
    pulled = _materialize_core(
        reference, image_dir, policy=policy, platform=platform, reset=True if reset is None else reset, quiet=quiet
    )
    meta = _read_meta(image_dir)
    digest = meta.get("manifest_digest") if meta else None
    return PullResult(
        image_dir=str(image_dir),
        reference=reference,
        digest=digest,
        action="pulled" if pulled else "up-to-date",
    )


def list_images(cache_dir: str | None = None) -> list[ImageRecord]:
    """Return every cached image as an :class:`ImageRecord`, sorted by name.

    Scans ``<cache>/oci/*/meta.json``. An orphan folder (present but meta
    missing/corrupt, e.g. a killed run before publish) is reported with
    ``reference=None`` so it can still be listed and removed. A missing/absent
    cache yields ``[]``.
    """
    cache = _cache_dir(cache_dir)
    oci_dir = cache / "oci"
    records: list[ImageRecord] = []
    if oci_dir.is_dir():
        for image_dir in oci_dir.iterdir():
            if not image_dir.is_dir():
                continue
            meta = _read_meta(image_dir)
            if meta is None:
                records.append(ImageRecord(name=image_dir.name, reference=None, digest=None, platform=None, updated_at=None))
                continue
            records.append(
                ImageRecord(
                    name=image_dir.name,
                    reference=meta.get("reference"),
                    digest=meta.get("manifest_digest"),
                    platform=meta.get("platform"),
                    updated_at=meta.get("updated_at"),
                )
            )
    records.sort(key=lambda record: record.name)
    return records


def remove_image(name: str, cache_dir: str | None = None) -> Path | None:
    """Remove an image's folder from the cache; return the removed path or ``None``.

    Resolves ``name`` name-first, matching :func:`_resolve_image_target`:

    1. an exact folder ``<cache>/oci/<name>`` (a previously-pulled image name);
       else
    2. a folder whose ``meta.reference`` equals ``name`` exactly (a stored URI);
       else
    3. a folder whose ``_sanitize_ref(reference)`` equals ``_sanitize_ref(name)``
       (handles the ``alpine:3.19`` vs ``docker://alpine:3.19`` transport
       discrepancy).

    Non-interactive: no confirmation prompt. Returns the removed path, or
    ``None`` if no image matches.
    """
    cache = _cache_dir(cache_dir)
    oci_dir = cache / "oci"
    if not oci_dir.is_dir():
        return None

    # 1. Exact folder (a previously-pulled image name).
    exact = oci_dir / name
    if exact.is_dir():
        _chmod_remove(exact)
        return exact

    # 2. Exact stored reference.
    for image_dir in oci_dir.iterdir():
        if not image_dir.is_dir():
            continue
        meta = _read_meta(image_dir)
        if meta and meta.get("reference") == name:
            _chmod_remove(image_dir)
            return image_dir

    # 3. Sanitized-reference match (transport prefix differences).
    ref_norm = _sanitize_ref(name)
    for image_dir in oci_dir.iterdir():
        if not image_dir.is_dir():
            continue
        meta = _read_meta(image_dir)
        if meta and meta.get("reference") and _sanitize_ref(meta["reference"]) == ref_norm:
            _chmod_remove(image_dir)
            return image_dir

    return None
