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
mount has been validated, and returns ``(lower, upper, work)`` host paths for
the caller to emit as bwrap ``--overlay-src`` / ``--overlay`` args.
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
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from agent_nook.config.config import Mount


__all__ = [
    "DigestLookupError",
    "OCIError",
    "cleanup",
    "extract_merged",
    "materialize",
    "resolve_digest",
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


def _sanitize_ref(reference: str) -> str:
    """Turn an OCI reference into a filesystem-safe directory name.

    Strips the transport prefix (``docker://``, ``oci:``, ``file:``) and
    replaces anything that is not ``[A-Za-z0-9._-]`` with ``_``, collapsing
    repeats so the result is a stable, collision-free directory name.
    """
    ref = reference
    for prefix in ("docker://", "oci:", "file:"):
        if ref.startswith(prefix):
            ref = ref[len(prefix) :]
            break
    # Replace anything that is not alphanumeric or ``-``/``_`` with ``_``. Dots
    # are replaced too (not just stripped): this avoids ``.``/``..`` directory
    # names and keeps the result uniform, at the cost of the negligible
    # ``foo.bar`` / ``foo_bar`` collision.
    sanitized = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in ref)
    while "__" in sanitized:
        sanitized = sanitized.replace("__", "_")
    sanitized = sanitized.strip("_")
    return sanitized or "image"


def _image_dir(cache: Path, reference: str) -> Path:
    """Return the per-image cache directory ``<cache>/oci/<sanitized-ref>``."""
    return cache / "oci" / _sanitize_ref(reference)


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
def _pull_to_layout(reference: str, layout_dir: Path) -> None:
    """Pull ``reference`` into an OCI layout at ``layout_dir`` via ``skopeo copy``."""
    layout_dir = Path(layout_dir)
    layout_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["skopeo", "copy", "--quiet", _skopeo_source(reference), f"oci:{layout_dir}"]
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=600)
    except FileNotFoundError as exc:
        raise OCIError("skopeo binary not found; install it (see README)") from exc
    if proc.returncode != 0:
        raise OCIError(f"skopeo copy failed: {proc.stderr.strip() or proc.stdout.strip()}")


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
    global _cleanup_registered
    if _cleanup_registered:
        return
    _cleanup_registered = True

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
    leaving ``lower/`` (the cached image) intact, so the next run starts clean
    from the already-cached image without re-pulling or re-extracting. A no-op
    when neither path exists.
    """
    removed = False
    for name in ("upper", "work"):
        target = image_dir / name
        if target.exists():
            _chmod_remove(target)
            removed = True
    if removed:
        _log().debug("reset oci overlay for %s (kept cached image)", image_dir)


def materialize(
    mount: Mount, cache_dir: str | None = None, pull: str | None = None, reset: bool | None = None
) -> tuple[str, str, str]:
    """Materialize an OCI mount's image and return ``(lower, upper, work)`` paths.

    Policy-aware (podman ``--pull`` style):

    - ``never`` (default): never contact the registry. Use the cached image;
      error if it is not cached.
    - ``newer``: resolve the digest (network). If unchanged, use the cache; if
      newer (or uncached), pull + extract + publish. On a network failure with
      no cache, error; with a cache, warn and reuse it.

    Args:
        mount: The validated ``oci`` :class:`~agent_nook.config.config.Mount`.
        cache_dir: Optional cache root (defaults to ``$XDG_CACHE_HOME/agent-nook``).
        pull: Optional override for ``mount.pull``.
        reset: Optional override for ``mount.reset``. When None, the mount's
            ``reset`` value is used. When True, discard the image's persistent
            overlay (``upper/`` and ``work/``) before applying the pull policy,
            keeping the cached image (``lower/``); the next run then starts
            clean from the already-cached image without re-pulling or
            re-extracting. A no-op when the image is not cached (``lower/``
            absent).

    Returns:
        A ``(lower, upper, work)`` tuple of absolute host paths for the bwrap
        ``--overlay-src`` / ``--overlay`` args.

    Raises:
        OCIError: If the image cannot be pulled, extracted, or published, or if
            ``never`` is requested for an uncached image.
        DigestLookupError: If ``newer`` is requested, the network is down, and
            no cached digest exists.
    """
    cache = _cache_dir(cache_dir)
    image_dir = _image_dir(cache, mount.image)
    lower = image_dir / "lower"
    upper = image_dir / "upper"
    work = image_dir / "work"

    # ``reset`` defaults to the mount's own value (like ``pull``), resolved
    # here so callers may override it explicitly.
    if reset is None:
        reset = mount.reset

    # Discard the persistent overlay (accumulated writes) before the policy
    # runs, starting the next run clean from the cached image. The cached
    # image (lower/) is kept; a re-pull below would discard upper/ anyway, so
    # this only matters for the up-to-date path. A no-op when lower/ is absent.
    if reset and lower.exists():
        _reset_oci_state(image_dir)

    policy = mount.pull if pull is None else pull
    if policy is None:
        policy = "never"
    meta = _read_meta(image_dir)

    if policy == "never":
        if lower.exists() and meta is not None:
            return str(lower), str(upper), str(work)
        raise OCIError(
            f"image '{mount.image}' is not cached and pull='never'; re-run with --pull newer (or set pull: newer) to fetch it"
        )

    # policy == "newer": resolve the digest, comparing against the cache.
    platform = mount.platform
    try:
        digest = _resolve_digest(mount.image, platform)
    except DigestLookupError as exc:
        if meta is None:
            raise OCIError(f"no network to resolve '{mount.image}' and it is not cached: {exc}") from exc
        _log().warning("skopeo unavailable (%s); using cached image", exc)
        up_to_date = True
        digest = meta["manifest_digest"]
    else:
        up_to_date = meta is not None and meta.get("manifest_digest") == digest

    if up_to_date and lower.exists():
        return str(lower), str(upper), str(work)

    _pull_and_extract(image_dir, mount.image, digest, platform)
    return str(image_dir / "lower"), str(image_dir / "upper"), str(image_dir / "work")


def _pull_and_extract(image_dir: Path, reference: str, digest: str, platform: str | None) -> None:
    """Pull to transient disk staging, extract, and publish (swap lower/)."""
    cache = image_dir.parent.parent
    staging_dir = _staging_dir(cache) / uuid.uuid4().hex
    layout_dir = staging_dir / "layout"
    rootfs_dir = staging_dir / "rootfs"
    _register_staging(staging_dir)
    try:
        _pull_to_layout(reference, layout_dir)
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
