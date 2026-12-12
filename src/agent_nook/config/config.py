"""Configuration dataclasses for the sandbox runner.

This module defines the core data structures used to represent sandbox
configurations. The configuration is loaded via ConfigLoader which validates
against a strict canonical schema.

## Validation Pipeline

The validation is layered across modules:

  **Layer 1 (loader.py, ConfigLoader._validate_structure()):**
    → Validates raw dicts against the canonical schema.
    → Ensures required fields are present and types are correct.
    → Rejects unknown keys, missing fields, wrong types.

  **Layer 2 (loader.py, ConfigLoader._parse_mounts()):**
    → Validates mount type enum values.
    → Validates required fields per mount type (e.g., tmpfs requires target).
    → Validates create-source (bool) / create-as (dir|file) options.
    → Validates overlay-src (list) / workdir (str) options for overlay mounts.
    → Transforms dicts into Mount dataclass instances.

  **Layer 2b (loader.py, ConfigLoader._ensure_run_mount()):**
    → Enforces a writable tmpfs `/run` by design. Inserts a tmpfs `/run`
      (appended after the user's mounts) when absent; honors an explicit
      tmpfs `/run` (size only); rejects any non-tmpfs `/run`. See the method
      docstring for the EROFS root-cause rationale.

  **Layer 3 (loader.py, ConfigLoader._parse_capabilities()):**
    → Ensures "drop" and "keep" are lists of strings (not dicts, ints, etc.).
    → Transforms into CapabilitySet dataclass.

  **Layer 4 (loader.py, ConfigLoader._parse_unshare()):**
    → Ensures namespace keys are valid and values are booleans.
    → Transforms into NamespaceSet dataclass.

  **Layer 5 (loader.py, ConfigLoader._parse_orchestration()):**
    → Validates orchestration entries: command (non-empty list of non-empty
      strings), socket (non-empty str, udp: rejected), wait-timeout (positive
      number), keep (bool). Unknown per-entry keys are rejected.
    → Transforms into OrchestrationEntry dataclass instances.

  **Layer 5b (loader.py, ConfigLoader._parse_secrets()):
    → Validates secret entries: name (non-empty, filename-safe), exactly one of
      file/command (file = non-empty host path; command = single string
      tokenized with shlex, no shell), env (optional non-empty str). Rejects
      entries with both or neither source, and unknown per-entry keys.
    → Transforms into Secret dataclass instances.

  **Layer 6 (config.py, SandboxConfig.__post_init__()):**
    → Enforces the dataclass invariant: at least one mount point is required.
      A config with zero mounts would create a completely empty sandbox.
    → This is the **last line of defense** before the config is used:
      every construction path (file, dict, programmatic) passes through it.

  **Layer 7 (sandbox/builder.py, BwrapBuilder.build()):**
    → Pure consumer: assumes config is already valid.
    → Does NOT repeat validation — it uses the validated config directly.
    → Errors here indicate a programming error (e.g., wrong type passed).

  **Layer 8 (sandbox/bwrap_sandbox.py, BwrapSandbox.run):**
    → Creates missing mount sources (create-source option) before execution.
    → Executes the command; handles runtime bwrap errors.
    → Does NOT repeat validation.

## Why multiple layers?

Each layer has a distinct purpose:
- Loader layers: structural validation of user input (YAML/JSON).
- Mount.build() / CapabilitySet / SandboxConfig.__post_init__:
  semantic validation that the dataclass invariants hold.
- No layer is truly redundant; each catches a different class of errors.
  Without Layer 1, raw dicts could slip through. Without Layer 6,
  semantically incorrect dataclass values could cause runtime failures.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from agent_nook.utils.logger import main_logger


if TYPE_CHECKING:
    from agent_nook.sandbox.oci import ResolvedUser


_logger = main_logger(__name__)


# Sentinel for SandboxConfig.uid / SandboxConfig.gid. The loader substitutes
# it for an OCI-image root (the whole sandbox root) when the user did not
# explicitly provide a uid/gid. The builder replaces it at build time with the
# image's own declared USER (from the image's config blob): an OCI root then
# runs as whatever USER the image specifies, or root (0:0) when the image
# declares none. A real uid is always >= 0, so -1 is an unambiguous "not yet
# resolved" marker that a CLI/config value can never collide with.
OCI_USER_UNRESOLVED = -1


@dataclass
class Mount:
    """A mount point for the sandbox.

    A single mount is specified as one of:

    - bind:        {"source": "/host/path", "target": "/sandbox/path"}
    - ro-bind:     {"source": "/host/path", "target": "/sandbox/path"}
    - dev-bind:    {"source": "/dev/sda", "target": "/sandbox/dev"}
    - bind-try:     {"source": "/host/path", "target": "/sandbox/path"}  # skip mount if source missing
    - ro-bind-try:  {"source": "/host/path", "target": "/sandbox/path"}  # skip mount if source missing
    - dev-bind-try: {"source": "/dev/sda", "target": "/sandbox/dev"}     # skip mount if source missing
    - tmpfs:       {"target": "/tmp", "size": "100M"}
    - proc:        {"target": "/proc"}
    - dev:         {"target": "/dev"}
    - dir:         {"target": "/workspace"}
    - overlay:     {"source": "/host/rw", "workdir": "/host/work", "target": "/sandbox/path",
                    "overlay-src": ["/host/lower1", "/host/lower2"]}
    - ro-overlay:  {"target": "/sandbox/path", "overlay-src": ["/host/lower1", "/host/lower2"]}
    - tmp-overlay: {"target": "/sandbox/path", "overlay-src": ["/host/lower1"]}
    - oci:         {"image": "ubuntu:24.04", "target": "/", "pull": "never", "persist": false,
                    "platform": "linux/amd64", "reset": true}

    ## Validation

    The build() method enforces the semantic invariants of a single mount:

      - Mount type must be one of: bind, ro-bind, dev-bind, bind-try, ro-bind-try,
        dev-bind-try, tmpfs, proc, dev, dir,
        overlay, ro-overlay, tmp-overlay, oci.
      - Bind/ro-bind/dev-bind and their *-try variants require both `source` and
        `target` to be non-None. `*-try` mounts (and `create-source`/`create-as`)
        are mutually exclusive: the try variants reject the source flags.
      - Dir/tmpfs require a non-None `target`.
      - Dev-bind(-try) requires `device=True`.
      - `create_as` must be "dir" or "file".
      - `overlay` requires `source` (RWSRC), `workdir`, `target` and at least one
        `overlay_src` layer; `ro-overlay` requires `target` and at least two
        `overlay_src` layers; `tmp-overlay` requires `target` and at least one
        `overlay_src` layer. `source`/`workdir` are forbidden for ro-overlay and
        tmp-overlay, and `overlay_src`/`workdir` for all non-overlay types.
      - `oci` requires `image` (the OCI reference); `target` defaults to "/"
        (a non-empty string is accepted as-is). `pull` (if set) must be
        "never" or "newer". `platform` (optional str) and `persist` (bool)
        are accepted as-is.

    build() is invoked by the builder (Layer 7, build_mounts_order()) when the
    bwrap command line is constructed. It is a defensive boundary that catches
    malformed Mount objects created or mutated programmatically. The
    config-level invariant (at least one mount point) is enforced earlier, at
    Layer 6, by SandboxConfig.__post_init__().

    The `create_source`/`create_as` options do NOT affect the bwrap command
    line: they are handled by the executor (Layer 8, BwrapSandbox.run()),
    which creates the missing host source path before bwrap starts.

    Args:
        source: The source path (required for bind, ro-bind, dev-bind types).
        target: The target path inside the sandbox (required for all types).
              For `oci` mounts it defaults to "/" (the image is the whole
              root) and is optional.
        type: The mount type. Must be one of: bind, ro-bind, dev-bind, bind-try,
              ro-bind-try, dev-bind-try, tmpfs,
              proc, dev, dir.
        device: True for dev-bind mounts (required when type="dev-bind").
        size: Human-readable size string for tmpfs mounts (e.g., "100M").
        create_source: When True, the host source path is created before the
              sandbox starts if it does not exist yet (missing parent
              directories are created as needed). Only meaningful for
              bind, ro-bind and dev-bind mounts. Default: False.
        create_as: What create_source should create: "dir" (a directory, the
              default) or "file" (an empty file; parent directories are
              created as needed). Only meaningful when create_source is True.
        overlay_src: Lower layers for overlay mounts, in bottom-to-top order:
              the first entry is the bottom of the stack, later entries shadow
              earlier ones, and for `overlay` mounts the `source` (RWSRC) layer
              sits above all of them. Only meaningful for overlay, ro-overlay
              and tmp-overlay mounts. Default: empty list.
        workdir: Internal kernel workdir for `overlay` mounts: a directory on
              the same filesystem as `source`, created when missing. Only
              meaningful for `overlay` mounts. Default: None.
        image: OCI image reference (e.g. `"ubuntu:24.04"`) for `oci` mounts.
              Used as the read-only lower layer of an overlay, so the sandbox
              root is a materialized image with a writable overlay on top.
              Only meaningful for `oci` mounts. Default: None.
        name: Folder name for the cached image, the equivalent of
              ``agent-nook image pull --name``. When unset, it is inferred
              from ``image`` (its sanitized reference, with the registry host
              stripped). Only meaningful for `oci` mounts. Default: None.
        platform: OCI platform selector (e.g. `"linux/amd64"`) for `oci`
              mounts. Optional; when unset, skopeo uses the host platform.
              Only meaningful for `oci` mounts. Default: None.
        pull: Pull policy for `oci` mounts: `"never"` (default, never contact
              the registry — error if uncached) or `"newer"` (auto-pull when
              the image digest has changed since the last materialization).
              Only meaningful for `oci` mounts. Default: None (treated as
              "never").
        persist: Whether `oci` mounts keep their writable overlay between runs.
              When True (default), a persistent overlay (`--overlay UPPER WORK
              /`) is emitted; when False, a transient tmpfs overlay
              (`--tmp-overlay /`) is used and writes are discarded on exit.
              Only meaningful for `oci` mounts. Default: True.
        reset: Whether the `oci` mount wipes its persistent overlay
              (``upper/`` and ``work/`` under the cache) before each run
              while keeping the cached image (``lower/``). When True (the
              default), every run starts fresh from the cached image, like
              starting a container — no writes carry over to the next run.
              When False, the persistent overlay is kept between runs so long
              activities can carry over; pair it with ``pull: never`` so an
              image update does not wipe the overlay (a re-pull always
              discards ``upper/``). Only meaningful for `oci` mounts.
              Default: True.
    """

    source: str | None = field(default=None, repr=False)
    target: str | None = field(default=None, repr=False)
    type: str = "bind"
    device: bool = False
    size: str = ""
    create_source: bool = False
    create_as: str = "dir"
    overlay_src: list[str] = field(default_factory=list)
    workdir: str | None = field(default=None, repr=False)
    image: str | None = field(default=None, repr=False)
    name: str | None = field(default=None, repr=False)
    platform: str | None = field(default=None, repr=False)
    pull: str | None = field(default=None, repr=False)
    persist: bool = True
    reset: bool = True
    # Computed at bwrap-build time (not settable in config): the minimal PATH
    # matching this mount's materialized image layout, used by the builder when
    # this oci mount is the sandbox root. None for non-oci mounts or before build.
    resolved_env_path: str | None = field(default=None, repr=False)
    # Computed at bwrap-build time (not settable in config): the best sandbox
    # entry-point interpreter (python3 / sh) found inside this mount's
    # materialized image, or None when the image has neither. Used by the
    # builder to decide how to pass secrets down. None for non-oci mounts or
    # before build.
    resolved_interpreter: str | None = field(default=None, repr=False)
    # The image's declared USER resolved to a concrete uid/gid, read from the
    # materialized layout during mount ordering. None unless this mount is an
    # oci root that declared a USER. The builder reads it to replace the
    # OCI_USER_UNRESOLVED sentinel set by the loader (see that constant).
    resolved_user: ResolvedUser | None = field(default=None, repr=False)

    def build(self, quiet: bool = True) -> list[str]:
        """Build the bwrap arguments for this mount.

        build() is invoked by the builder (Layer 7, build_mounts_order())
        when the bwrap command line is constructed. It validates that the
        Mount's type and fields are semantically consistent.

        Args:
            quiet: When True (the default), keep any OCI pull silent
                (skopeo ``--quiet`` with captured output). When False, let
                skopeo stream its per-blob pull progress report to the
                terminal. Only affects ``oci`` mounts; ignored otherwise.

        Validation performed:
          - Mount type must be one of: bind, ro-bind, dev-bind, bind-try, ro-bind-try,
            dev-bind-try, tmpfs, proc, dev, dir,
            overlay, ro-overlay, tmp-overlay, oci.
          - Bind/ro-bind/dev-bind and their *-try variants require both `source` and
            `target` to be non-None. `*-try` mounts (and `create-source`/`create-as`)
            are mutually exclusive: the try variants reject the source flags.
          - Dir/tmpfs require a non-None `target`.
          - Dev-bind(-try) requires `device=True`.
          - `create_as` must be "dir" or "file".
          - Size is parsed and converted to bytes for tmpfs.
          - `overlay` requires `source` (RWSRC), `workdir`, `target` and at least
            one `overlay_src` layer; `ro-overlay` requires `target` and at least
            two `overlay_src` layers; `tmp-overlay` requires `target` and at least
            one `overlay_src` layer. `source`/`workdir` are rejected for
            ro-overlay and tmp-overlay; `overlay_src`/`workdir` are rejected for
            non-overlay types.
          - `oci` requires `image`; `target` defaults to "/" (a non-empty
            string is accepted as-is). `pull` (if set) must be "never" or
            "newer".

        Without this check, a Mount created programmatically with invalid
        fields could slip through to the bwrap builder, causing cryptic
        runtime errors or incorrect behavior. The config-level invariant
        (at least one mount point) is enforced by SandboxConfig.__post_init__().

        Returns:
            A list of bwrap CLI arguments for this mount.

        Raises:
            ValueError: If the mount is malformed (missing required fields,
                invalid type, or dev-bind without device=True).
        """
        args: list[str] = []
        mount_type = self.type.lower().strip()

        if mount_type not in (
            "bind",
            "ro-bind",
            "dev-bind",
            "bind-try",
            "ro-bind-try",
            "dev-bind-try",
            "tmpfs",
            "proc",
            "dev",
            "dir",
            "overlay",
            "ro-overlay",
            "tmp-overlay",
            "oci",
        ):
            raise ValueError(
                f"Unknown mount type: {self.type}. "
                "Valid types: bind, ro-bind, dev-bind, bind-try, ro-bind-try, dev-bind-try, tmpfs, proc, dev, dir, overlay, ro-overlay, tmp-overlay, oci"
            )

        if self.create_as not in ("dir", "file"):
            raise ValueError(f"Invalid create-as value: {self.create_as!r}. Valid values: 'dir', 'file'")

        if mount_type in ("overlay", "ro-overlay", "tmp-overlay"):
            return self._build_overlay_args(mount_type)

        if mount_type == "oci":
            return self._build_oci_args(quiet=quiet)

        if self.overlay_src or self.workdir is not None:
            raise ValueError(
                f"Mount type '{self.type}' does not support 'overlay-src'/'workdir' "
                "(only overlay, ro-overlay and tmp-overlay mounts do)"
            )

        if mount_type in ("bind", "ro-bind", "dev-bind", "bind-try", "ro-bind-try", "dev-bind-try"):
            if self.source is None:
                raise ValueError(f"Mount type '{self.type}' requires a non-empty source")
            if self.target is None:
                raise ValueError(f"Mount type '{self.type}' requires a non-empty target")

            # _bind_flag() is the single source of truth for the flag (and the
            # dev-bind device check); it appends '-try' for the skip-if-missing
            # variants so the emitted flag mirrors bwrap's --bind-try etc.
            args.extend([self._bind_flag(), self.source, self.target])

        elif mount_type == "tmpfs":
            if self.target is None:
                raise ValueError("tmpfs mount requires a target")
            size_bytes = self._parse_size(self.size)
            # bwrap's --size must precede the following --tmpfs; it sets the
            # size (in bytes) of the *next* tmpfs mount. Emitting the size as a
            # positional argument to --tmpfs (e.g. --tmpfs /tmp 4294967296) is
            # invalid and ignored by bwrap.
            if size_bytes is not None and size_bytes > 0:
                args.extend(["--size", str(size_bytes), "--tmpfs", self.target])
            else:
                args.extend(["--tmpfs", self.target])

        elif mount_type == "proc":
            if self.target is None:
                args.extend(["--proc", "/proc"])
            else:
                args.extend(["--proc", self.target])

        elif mount_type == "dev":
            if self.target is None:
                args.extend(["--dev", "/dev"])
            else:
                args.extend(["--dev", self.target])

        elif mount_type == "dir":
            if self.target is None:
                raise ValueError("dir mount requires a target")
            args.extend(["--dir", self.target])

        return args

    def _bind_flag(self) -> str:
        """Return the bwrap flag for this bind-family mount.

        Maps the mount type to its base flag (``--bind``/``--ro-bind``/
        ``--dev-bind``) and appends ``-try`` for the ``*-try`` variants, so the
        emitted flag mirrors bwrap's ``--bind-try``/``--ro-bind-try``/
        ``--dev-bind-try``: the mount is skipped when the source does not exist.
        This is the single source of truth for the flag, which keeps the
        ``dev-bind`` ``device=True`` requirement validated in exactly one place.

        Returns:
            One of ``--bind``, ``--ro-bind``, ``--dev-bind`` or the matching
            ``-try`` form.

        Raises:
            ValueError: If this is a ``dev-bind(-try)`` mount without
                ``device=True``.
        """
        mount_type = self.type.lower().strip()
        if mount_type.startswith("dev-bind"):
            if not self.device:
                raise ValueError(
                    f"Mount type '{self.type}' requires device=True: "
                    f"mount({self.source!r}, target={self.target!r}, "
                    f"type='{self.type}', device=True)"
                )
            prefix = "--dev-bind"
        elif mount_type.startswith("ro-bind"):
            prefix = "--ro-bind"
        else:
            prefix = "--bind"
        return f"{prefix}-try" if mount_type.endswith("-try") else prefix

    def _build_overlay_args(self, mount_type: str) -> list[str]:
        """Build the bwrap arguments for overlay, ro-overlay and tmp-overlay mounts.

        Emits one ``--overlay-src`` argument per lower layer in bottom-to-top
        order (first layer = bottom of the stack), followed by the overlay
        mount flag itself. Enforces the per-type invariants:

          - overlay:     source (RWSRC), workdir and target required; at least
                         one overlay_src layer
          - ro-overlay:  target required; at least two overlay_src layers;
                         source/workdir forbidden
          - tmp-overlay: target required; at least one overlay_src layer;
                         source/workdir forbidden

        Args:
            mount_type: The normalized mount type (already validated as one of
                the three overlay types by build()).

        Returns:
            A list of bwrap CLI arguments for this mount.

        Raises:
            ValueError: If a required field is missing, a forbidden field is
                set, or the number of lower layers is insufficient.
        """
        if self.target is None:
            raise ValueError(f"{mount_type} mount requires a target")

        for src in self.overlay_src:
            if not isinstance(src, str) or not src:
                raise ValueError(f"{mount_type} mount overlay-src layers must be non-empty strings")

        args: list[str] = []
        for src in self.overlay_src:
            args.extend(["--overlay-src", src])

        if mount_type == "overlay":
            if self.source is None:
                raise ValueError("overlay mount requires a source (the read-write layer, RWSRC)")
            if not self.workdir:
                raise ValueError("overlay mount requires a workdir (a directory on the same filesystem as the source)")
            if len(self.overlay_src) < 1:
                raise ValueError("overlay mount requires at least one overlay-src layer")
            args.extend(["--overlay", self.source, self.workdir, self.target])
        elif mount_type == "ro-overlay":
            if self.source is not None or self.workdir is not None:
                raise ValueError("ro-overlay mount does not accept 'source' or 'workdir'; use overlay-src layers")
            if len(self.overlay_src) < 2:
                raise ValueError("ro-overlay mount requires at least two overlay-src layers")
            args.extend(["--ro-overlay", self.target])
        else:  # tmp-overlay
            if self.source is not None or self.workdir is not None:
                raise ValueError("tmp-overlay mount does not accept 'source' or 'workdir'; use overlay-src layers")
            if len(self.overlay_src) < 1:
                raise ValueError("tmp-overlay mount requires at least one overlay-src layer")
            args.extend(["--tmp-overlay", self.target])

        return args

    def _build_oci_args(self, quiet: bool = True) -> list[str]:
        """Build the bwrap arguments for an OCI-image root mount.

        Materializes the OCI image as a read-only lower layer and emits an
        overlay mount on top, so the sandbox root is a materialized image with
        a writable overlay — the original image is never modified. Writes are
        either persistent (``persist: true`` -> ``--overlay UPPER WORK /``) or
        transient (``persist: false`` -> ``--tmp-overlay /``).

        Validation performed:
          - ``image`` is required (the OCI reference, e.g. ``"ubuntu:24.04"``).
          - ``name`` (optional) sets the cached image's folder name (the
            equivalent of ``--name``); when unset, it is inferred from
            ``image`` (its sanitized reference, registry host excluded).
          - ``target`` defaults to ``/`` (an OCI image is the whole root); a
            non-empty string is accepted as-is.
          - ``pull`` (optional) must be ``never`` or ``newer``.
          - ``platform`` (optional str) and ``persist`` (bool) are accepted as-is.

        Args:
            quiet: When True (the default), keep the pull silent (skopeo
                ``--quiet`` with captured output). When False, let skopeo stream
                its per-blob progress report to the terminal.

        Returns:
            A list of bwrap CLI arguments for this mount.

        Raises:
            ValueError: If the mount is malformed (missing image, a non-string
                target, or an invalid pull policy).
        """
        if self.image is None:
            raise ValueError("oci mount requires a non-empty 'image' (the OCI image reference, e.g. 'ubuntu:24.04')")
        if self.name is not None and (not isinstance(self.name, str) or not self.name):
            raise ValueError("oci mount 'name' must be a non-empty string")
        # An OCI image is the whole root, so the mount target defaults to "/".
        # A different (non-empty) target is allowed rather than rejected.
        if self.target is not None and (not isinstance(self.target, str) or not self.target):
            raise ValueError("oci mount target must be a non-empty string")
        target = self.target or "/"
        if self.pull is not None and self.pull not in ("never", "newer"):
            raise ValueError(f"oci mount 'pull' must be 'never' or 'newer', got {self.pull!r}")
        if self.overlay_src or self.workdir is not None:
            raise ValueError(
                f"Mount type '{self.type}' does not support 'overlay-src'/'workdir' "
                "(only overlay, ro-overlay and tmp-overlay mounts do)"
            )

        # Lazy import: sandbox/oci.py imports zstandard (native), which we do
        # not want pulled in at config.py module load. Placed after validation
        # so a malformed oci mount raises a clear ValueError before touching it.
        from agent_nook.sandbox.oci import materialize
        from agent_nook.sandbox.oci import resolve_image_user
        from agent_nook.sandbox.oci import resolve_interpreter
        from agent_nook.sandbox.oci import resolve_root_path

        lower, upper, work, image_dir = materialize(self, reset=self.reset, quiet=quiet)
        # Record the image's own PATH layout for the builder (root is this image).
        self.resolved_env_path = resolve_root_path(lower)
        # Record the image's declared USER as a concrete uid/gid so the builder
        # can honor it when resolving the OCI_USER_UNRESOLVED sentinel: None
        # means the image declares no user (the builder then defaults to root).
        self.resolved_user = resolve_image_user(image_dir, lower)
        # Record the best entry-point interpreter (python3 / sh) for the builder
        # to decide how to pass secrets down; None means the image can't run the
        # secret wrapper (handled as a clean error by the builder).
        interpreter = resolve_interpreter(lower)
        self.resolved_interpreter = interpreter.name if interpreter is not None else None
        args: list[str] = ["--overlay-src", lower]
        if self.persist:
            args.extend(["--overlay", upper, work, target])
        else:
            args.extend(["--tmp-overlay", target])
        return args

    @staticmethod
    def _parse_size(size_str: str) -> int | None:
        """Parse a human-readable size string into bytes.

        Args:
            size_str: Size string like "100M", "500G", "1024K", or "100".

        Returns:
            Size in bytes, or None if the input is empty or invalid.

        Raises:
            ValueError: If the format is invalid.
        """
        if not size_str:
            return None

        size_str = str(size_str).strip()
        if not size_str:
            return None

        units = {
            "B": 1,
            "K": 1024,
            "KB": 1024,
            "M": 1_048_576,
            "GB": 1_073_741_824,
            "G": 1_073_741_824,
            "T": 1_099_511_627_776,
            "TB": 1_099_511_627_776,
        }

        # Pattern: number (with optional decimal) followed by optional unit
        # Unit can be any alphabetic characters (we validate separately)
        match = __import__("re").compile(r"^\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*$").match(size_str)
        if not match:
            raise ValueError(
                f"Invalid size format: '{size_str}'. "
                f"Expected format: <number>U where U is B, K, KB, M, G, GB, T, or TB. "
                f"Examples: '1024', '100M', '500G', '1024K'"
            )

        num = float(match.group(1))
        unit = match.group(2)

        if not unit:
            return int(num)

        if unit not in units:
            raise ValueError(f"Invalid size suffix: '{unit}'. Valid suffixes: B, K, KB, M, G, GB, T, TB.")

        return int(num * units[unit])


class CapabilitySet:
    """Capability drop/add configuration.

    This is **Layer 6** of the validation pipeline. The ConfigLoader
    (Layer 3) validates that "drop" and "keep" are lists of strings,
    then stores the validated data here. This class does not re-validate;
    it is a pure container for the already-validated capability sets.

    Drop capabilities explicitly using the "drop" field.
    List capabilities to keep using the "keep" field.

    Example:
        CapabilitySet(dropped=["ALL"], kept=["CAP_CHOWN", "CAP_NET_BIND_SERVICE"])

    Notes:
        - Capability names are passed through unchanged to bwrap.
          Short names (e.g., "CHOWN") are NOT normalized. Use fully
          qualified names (e.g., "CAP_DAC_READ_SEARCH").
        - bwrap will reject unknown capability names with a native error.

    Attributes:
        dropped: List of capability names to drop (e.g., ["ALL", "CAP_SYS_ADMIN"]).
        kept: List of capability names to explicitly keep (e.g., ["CAP_CHOWN"]).
    """

    def __init__(self, dropped: list[str] | None = None, kept: list[str] | None = None):
        self._dropped: list[str] = dropped if dropped is not None else []
        self._kept: list[str] = kept if kept is not None else []

    @property
    def dropped(self) -> list[str]:
        return self._dropped

    @property
    def kept(self) -> list[str]:
        return self._kept

    def build(self) -> list[str]:
        """Convert to bwrap --cap-drop and --cap-add arguments.

        Capability names are expected to be fully qualified (e.g.,
        "CAP_DAC_READ_SEARCH"). Short names are NOT normalized —
        users must use the full name.

        Returns:
            A list of bwrap CLI arguments.
        """
        args: list[str] = []
        if self._dropped:
            for cap in self._dropped:
                args.extend(["--cap-drop", cap])
        for cap in self._kept:
            args.extend(["--cap-add", cap])
        return args

    def __repr__(self) -> str:
        return f"CapabilitySet(dropped={self._dropped!r}, kept={self._kept!r})"


class NamespaceSet:
    """Namespaces to unshare.

    This is **Layer 6** of the validation pipeline. The ConfigLoader
    (Layer 4) validates that namespace keys are valid and values are
    booleans, then stores the validated data here. This class does not
    re-validate; it is a pure container for the already-validated
    namespace configuration.

    Only namespaces explicitly set to True will be unshared.
    Unspecified namespaces remain shared.

    Attributes:
        pid: Unshare PID namespace (isolates the sandbox process).
        uts: Unshare UTS namespace (isolates hostname).
        ipc: Unshare IPC namespace.
        cgroup: Unshare cgroup namespace.
        user: Unshare user namespace.
        network: Unshare network namespace.
    """

    def __init__(
        self, pid: bool = False, uts: bool = False, ipc: bool = False, cgroup: bool = False, user: bool = False, network: bool = False
    ):
        self.pid = pid
        self.uts = uts
        self.ipc = ipc
        self.cgroup = cgroup
        self.user = user
        self.network = network

    @property
    def namespaces(self) -> list[str]:
        """Return list of namespace names to unshare, sorted alphabetically."""
        ns_list: list[str] = []
        if self.cgroup:
            ns_list.append("cgroup")
        if self.ipc:
            ns_list.append("ipc")
        if self.network:
            ns_list.append("network")
        if self.pid:
            ns_list.append("pid")
        if self.uts:
            ns_list.append("uts")
        if self.user:
            ns_list.append("user")
        return ns_list

    def __repr__(self) -> str:
        return (
            f"NamespaceSet(pid={self.pid}, uts={self.uts}, ipc={self.ipc}, "
            f"cgroup={self.cgroup}, user={self.user}, network={self.network})"
        )


@dataclass(frozen=True)
class OrchestrationEntry:
    """An external command started on the host before the sandbox.

    This is a **Layer 6** container in the validation pipeline. The
    ConfigLoader (Layer 5, `_parse_orchestration`) validates the raw YAML
    entries, then stores the validated data here. This class does not
    re-validate; it is a pure value object.

    The orchestrator (sandbox runtime) starts every entry's command before
    the sandbox, waits until its socket is listening (up to
    ``wait_timeout`` seconds), and — unless ``keep`` is set — stops the
    command after the sandbox exits (SIGTERM, then SIGKILL after 5 s).

    The socket is **not** a static path here: it is generated at run time
    (``{name}-{pid}-{counter}.sock`` in ``$XDG_RUNTIME_DIR/agent-nook``, or
    ``/tmp`` if that is unset). When ``track_socket`` is true, the orchestrator
    substitutes ``${STDIO_SOCKET_PATH}`` (full host path),
    ``${STDIO_SOCKET_NAME}`` (basename) and ``${STDIO_SOCKET_DIR}`` (the
    directory the socket is reserved in) into this entry's argv before
    launching it — the directory placeholder lets a command bind-mount the
    containing directory (e.g. for a container) even though the socket file
    does not exist yet. Inside the sandbox sets ``STDIO_SOCKET_PATH`` (to the
    socket's ``/run`` location) and bind-mounts the socket there — so the
    sandbox-side ``stdio_stub.py`` reads the path from the environment instead
    of a hard-coded argument. This lets parallel ``agent-nook`` runs use
    distinct sockets instead of colliding on a shared path.

    The ``command`` is configured in the sandbox YAML as a **single command
    string**; the ConfigLoader normalizes it into the argument list shown
    here with ``shlex.split`` (no shell is involved — the orchestrator
    passes this list straight to ``subprocess.Popen``).

    Example (the YAML stores the single string; the loader normalizes it):
        OrchestrationEntry(
            command=["stdio-bridge", "--listen", "${STDIO_SOCKET_PATH}", "--",
                     "node", "index.js"],
            track_socket=True,
        )

    Attributes:
        command: The argv list the orchestrator passes to
            ``subprocess.Popen`` (no shell); always >= 1 element. Configured
            as a single string in the YAML and normalized by the loader.
        track_socket: If true, agent-nook generates a unique socket name for
            this entry at run time and wires it into the command (placeholder
            substitution) and the sandbox (env var + ``/run`` bind-mount).
            Default False.
        wait_timeout: Seconds to wait for the socket before failing (default 30).
        keep: Leave the command running after the sandbox exits (default False).
    """

    command: list[str]
    track_socket: bool = False
    wait_timeout: int | float = 30
    keep: bool = False


@dataclass(frozen=True)
class Secret:
    """A single secret passed into the sandbox as a file at ``/run/secrets/<name>``.

    This is a **Layer 6** container in the validation pipeline. The
    ConfigLoader (Layer 5, `_parse_secrets`) validates the raw YAML entry, then
    stores the validated data here. This class does not re-validate; it is a
    pure value object.

    The secret's value is read on the host (from a file, or from the stdout of a
    command run with no shell) and materialized to a private temp file, then
    bind-mounted read-only at ``/run/secrets/<name>`` inside the sandbox. When
    ``env_var`` is set, the wrapper (``secrets_env.py``) also exports that
    variable inside the sandbox — reading the value from the file at start.

    The ``command`` is configured as a **single string** in the YAML; the loader
    normalizes it into the argv list shown here with ``shlex.split`` (no shell is
    involved at execution time — the sandbox runs it via ``subprocess``).

    Args:
        name: The secret's filename-safe name; the secret is available at
            ``/run/secrets/<name>`` inside the sandbox.
        source_file: Host path to read the secret from (mutually exclusive with
            ``source_command``).
        source_command: Host command (single YAML string, tokenized with shlex,
            no shell) whose stdout is the secret (mutually exclusive with
            ``source_file``).
        env_var: Optional environment variable name to export inside the
            sandbox (read from ``/run/secrets/<name>`` by ``secrets_env.py``).
            When ``None`` the secret is file-only.
    """

    name: str
    source_file: str | None = None
    source_command: list[str] | None = None
    env_var: str | None = None


@dataclass
class SandboxConfig:
    """Complete sandbox configuration.

    Mounts can use the unified type system:
        - type: "bind"       → --bind SRC DEST
        - type: "ro-bind"    → --ro-bind SRC DEST
        - type: "dev-bind"   → --dev-bind SRC DEST
        - type: "bind-try"   → --bind-try SRC DEST (skipped if source missing)
        - type: "ro-bind-try"→ --ro-bind-try SRC DEST (skipped if source missing)
        - type: "dev-bind-try"→ --dev-bind-try SRC DEST (skipped if source missing)
        - type: "tmpfs"     → --size SIZE --tmpfs TARGET
        - type: "proc"      → --proc TARGET
        - type: "dev"       → --dev TARGET
        - type: "dir"       → --dir TARGET

    Timeout:
        - timeout: int, float or None (default) → No timeout
        - timeout: 60                    → Command fails after 60s
        - timeout: 0.5                   → Command fails after half a second

    Identity:
        - uid: int or None (default) → Override handling depends on the sandbox
          root. For an ``oci`` mount (the whole root) the loader substitutes the
          ``OCI_USER_UNRESOLVED`` sentinel when unset: the host user almost
          never exists inside a bare image, so the builder resolves the sentinel
          to the image's own declared USER (or root, 0:0, when the image
          declares none). For a host/bind root the default is ``None`` (run as
          the host user). An explicit CLI/config value always wins. When set
          (a real uid), bwrap's --uid runs it as this uid.
          Requires --unshare-user (enabled by default in the config).
        - gid: int or None (default) → Same, for the group (bwrap's --gid).

    Orchestration:
        - orchestration: list of OrchestrationEntry (default: empty)
        - Commands started on the host just before the sandbox; agent-nook
          waits for each entry's socket to be listening before starting the
          sandbox, and stops non-kept entries after the sandbox exits.

    ## Validation Pipeline

    The SandboxConfig sits at **Layer 5** of the validation pipeline.
    ConfigLoader loads and validates config from YAML/JSON files, producing
    a fully-validated SandboxConfig dataclass. The dataclass invariants
    (e.g., mounts must be valid Mount objects) are enforced by ConfigLoader.

    BwrapBuilder (Layer 6) consumes the already-validated config and produces
    the final bwrap command line.

    ## Usage

    ```python
    from agent_nook.sandbox import BwrapSandbox

    # Preferred: use BwrapSandbox.run() which handles everything
    result = BwrapSandbox.run(
        command=["python3", "agent.py"],
        config=config,
        timeout=60,
    )

    # Or build the command line manually
    from agent_nook.sandbox.builder import BwrapBuilder
    cmd = BwrapBuilder(config).build(["python3", "agent.py"])
    ```
    """

    name: str
    chdir: str | None = None
    mounts: list[Mount] = field(default_factory=list)
    capabilities: CapabilitySet = field(default_factory=CapabilitySet)
    unshare: NamespaceSet = field(default_factory=NamespaceSet)
    orchestration: list[OrchestrationEntry] = field(default_factory=list)
    secrets: list[Secret] = field(default_factory=list)
    die_with_parent: bool = True
    new_session: bool = True
    uid: int | None = None
    gid: int | None = None
    hostname: str | None = None
    timeout: int | float | None = None
    env_vars: dict[str, str] = field(default_factory=dict)
    unset_vars: str = ""  # Comma-separated list of variable names to unset
    _raw_config: dict[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        """Enforce dataclass invariants on construction (Layer 6 of the pipeline).

        This is the **last line of defense**: every SandboxConfig — whether
        loaded from a file, parsed from a dict with CLI overrides, or
        constructed programmatically — passes through here before use.

        Raises:
            ConfigValidationError: If the config defines no mount points.
                A sandbox with zero mounts has a completely empty root and
                bwrap fails at runtime with a cryptic execvp error.
        """
        if not self.mounts:
            raise ConfigValidationError(
                "at least one mount point is required: the sandbox root would be empty "
                "(add a mount to the config file or pass --bind SRC:DEST)"
            )

    def validate(self) -> None:
        """Run full validation.

        Note: Structural validation (field types, required fields) is performed
        by ConfigLoader._validate_structure() during load. This method only
        performs runtime checks that cannot be expressed in the canonical schema:
          - unshare.network implies unshare.uts and unshare.ipc
        """
        if self.unshare.network:
            if not self.unshare.uts:
                self.unshare.uts = True
            if not self.unshare.ipc:
                self.unshare.ipc = True


class ConfigValidationError(Exception):
    """Raised when configuration validation fails."""


__all__ = [
    "CapabilitySet",
    "ConfigValidationError",
    "Mount",
    "NamespaceSet",
    "OrchestrationEntry",
    "SandboxConfig",
    "Secret",
]
