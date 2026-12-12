"""Sandbox builder for bubblewrap commands.

Provides a dataclass-driven API for building bwrap command lines.
Accepts ONLY SandboxConfig dataclass — no dict normalization.

## Validation Pipeline

The BwrapBuilder sits at **Layer 6** of the validation pipeline. By design,
it performs **NO** validation — it assumes the config has already passed
through all previous layers:

```
Layer 1: ConfigLoader._validate_structure()      → schema check
Layer 2: ConfigLoader._parse_mounts()            → mount type/fields check
Layer 3: ConfigLoader._parse_capabilities()      → cap list-of-strings check
Layer 4: ConfigLoader._parse_unshare()           → ns key/type check
Layer 5: ConfigLoader._parse_orchestration()     → orchestration entry check
Layer 6: SandboxConfig.__post_init__() → non-empty mounts gate
Layer 7: BwrapBuilder.build()                    → uses validated config
```

The builder is a **pure consumer** — it transforms validated data into
a bwrap command line. It does not repeat validation because:
  - The config is guaranteed valid by Layer 6 (__post_init__).
  - Re-validating here would be redundant and error-prone.
  - If an error occurs, the config has already failed validation upstream.

## When errors occur in the builder

If BwrapBuilder encounters invalid data, it is a bug in the code path
that produced the config (e.g., using a raw dict instead of a
ConfigLoader-loaded SandboxConfig). The builder will raise an error
with a clear message pointing to the root cause.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agent_nook.config.config import OCI_USER_UNRESOLVED
from agent_nook.config.config import SandboxConfig


if TYPE_CHECKING:
    from agent_nook.sandbox.oci import ResolvedUser
    from agent_nook.sandbox.secret import SecretsBundle


# In-sandbox root into which secrets are read-only bind-mounted. Mirrors
# ``agent_nook.sandbox.secret._SECRETS_DIR`` (the per-secret target prefix).
_SECRETS_DIR = "/run/secrets"


def build_mounts_order(config: SandboxConfig, quiet: bool = True) -> list[list[str]]:
    """Build a topologically-sorted list of mount arguments for the sandbox.

    All mount types are considered together. The result guarantees that
    for any two mounts where one is a parent directory of the other,
    the parent's mount arguments appear before the child's mount arguments.

    When multiple mounts target the same path (conflicting mount types),
    their arguments are combined in the order mounts appear in the config.

    This is critical because bwrap applies mount arguments in order of
    appearance on the command line. Without proper ordering, bwrap fails
    with "no such file or directory" errors when a child mount point is
    created before its parent.

    Example:
        Config with:
          Mount(type="tmpfs", target="/home/user/git")
          Mount(type="ro-bind", source="/host/home", target="/home")
        Produces:
          ["--ro-bind", "/host/home", "/home", "--tmpfs", "/home/user/git"]

    Args:
        config: The SandboxConfig containing mounts.
        quiet: When True (the default), keep any OCI pull silent. When False,
            let skopeo stream its per-blob progress report to the terminal.

    Returns:
        A list of lists, where each inner list contains the bwrap arguments
        for a single mount point. The outer list is ordered so that parents
        appear before children.

    Raises:
        RuntimeError: If the topological sort detects a cycle or
            unreachable node (should not happen with valid configs).
    """
    # First pass: collect all mount points and their arguments.
    # When multiple mounts target the same path, combine their arguments.
    mount_args: dict[str, list[str]] = {}

    for mount in config.mounts:
        target = mount.target or ""
        if target in mount_args:
            # Multiple mounts target the same path — combine their args
            mount_args[target].extend(mount.build(quiet=quiet))
        else:
            mount_args[target] = mount.build(quiet=quiet)

    # Second pass: build dependency graph using pre-computed mount_points
    mount_points: set[str] = set(mount_args.keys())

    children_of: dict[str, list[str]] = defaultdict(list)
    for mount in config.mounts:
        target = mount.target or ""
        # Find all ancestor directories of this mount point.
        # For target "/home/user/git", ancestors are "/home/user" and "/home".
        # Only those ancestors that are ALSO mount points are included.
        path_parts = target.replace("\\", "/").split("/")
        for i in range(1, len(path_parts)):
            parent = "/".join(path_parts[:i])
            if parent and not parent.startswith("."):
                if parent in mount_points:
                    children_of[parent].append(target)

    # Topological sort: parents before children (Kahn's algorithm)
    in_degree: dict[str, int] = dict.fromkeys(mount_points, 0)
    for _parent, children in children_of.items():
        for child in children:
            in_degree[child] += 1

    queue: deque[str] = deque()
    for tp in sorted(mount_points):
        if in_degree[tp] == 0:
            queue.append(tp)

    sorted_mounts: list[str] = []
    while queue:
        current = queue.popleft()
        sorted_mounts.append(current)
        for child in sorted(children_of[current]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    if len(sorted_mounts) != len(mount_points):
        unreachable = sorted(mount_points - set(sorted_mounts))
        raise RuntimeError(
            f"Topological sort failed: {len(unreachable)} unreachable mount point(s): "
            f"{unreachable}. This indicates a cycle or conflicting mount "
            f"configuration. Each mount point must be a root of the dependency "
            f"DAG or have a reachable parent chain from a root."
        )

    # Build the final ordered argument list
    result: list[list[str]] = []
    for target in sorted_mounts:
        result.append(mount_args[target])

    return result


# Minimal system PATH injected into the sandbox only when it would otherwise
# run with no PATH at all (see BwrapBuilder.build). Without a PATH, bwrap
# cannot resolve bare command names, so every command fails. Mirrors the
# default PATH systemd and container runtimes set when none is defined.
_DEFAULT_SANDBOX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _oci_root_path(mounts) -> str | None:
    """The image-appropriate PATH for an ``oci`` root mount, or None.

    Reads ``resolved_env_path`` (computed by the builder during mount ordering
    from the materialized image layout). Only the OCI image itself is inspected,
    never the surrounding mount chain.
    """
    for mount in mounts:
        if getattr(mount, "type", None) == "oci" and mount.resolved_env_path:
            return mount.resolved_env_path
    return None


def _oci_interpreter(mounts) -> str | None:
    """The sandbox entry-point interpreter for an ``oci`` root mount, or None.

    Reads ``resolved_interpreter`` (computed by the builder during mount
    ordering from the materialized image layout). Returns ``"python3"`` or
    ``"sh"`` — whichever the image can run — or ``None`` when the image has
    neither. Only meaningful when the root *is* an OCI image (see
    ``_has_oci_root``): for a non-OCI root the caller does not consult this.
    """
    for mount in mounts:
        if getattr(mount, "type", None) == "oci" and mount.resolved_interpreter:
            return mount.resolved_interpreter
    return None


def _oci_resolved_user(mounts) -> ResolvedUser | None:
    """The image's declared USER as uid/gid for an ``oci`` root mount, or None.

    Reads ``resolved_user`` (computed by the builder during mount ordering from
    the materialized image layout via :func:`agent_nook.sandbox.oci.resolve_image_user`).
    Returns ``None`` when no mount is an OCI root or the image declares no user
    (the builder then defaults to root, ``0:0``). Only the OCI image itself is
    inspected, never the surrounding mount chain.
    """
    for mount in mounts:
        if getattr(mount, "type", None) == "oci" and mount.resolved_user is not None:
            return mount.resolved_user
    return None


def _has_oci_root(mounts) -> bool:
    """Whether any mount declares an ``oci`` root.

    The secrets wrapper must be run through an interpreter the sandbox
    provides. For an OCI image that interpreter is resolved from the image
    (``_oci_interpreter``); for a host-filesystem root it is the host's own
    ``python3``. Detection is by mount ``type``, not by whether the image has
    an interpreter — an empty image still *is* an OCI root and must raise a
    clear error rather than silently fall back to a host interpreter.
    """
    return any(getattr(m, "type", None) == "oci" for m in mounts)


# Host path bind-mounted read-only into an OCI-image root so the sandbox keeps
# the host's resolver configuration. Container images frequently ship without
# /etc/resolv.conf, which breaks DNS resolution and therefore all network use
# inside the sandbox.
_RESOLV_CONF = "/etc/resolv.conf"


def _resolv_conf_bind_source(mounts) -> str | None:
    """Host source to bind as ``/etc/resolv.conf`` for an OCI-image root, or None.

    Returns None unless an ``oci`` mount targets "/" (the image is the whole
    root) and no other mount already targets /etc/resolv.conf (an explicit
    config mount must not be overridden).

    When the host /etc/resolv.conf is a symlink (common on systemd hosts, where
    it points at e.g. /run/systemd/resolve/stub-resolv.conf), its real target
    is returned so the sandbox binds the resolved file rather than a link whose
    target is absent inside it. A regular file is bound as-is.
    """
    has_oci_root = any(getattr(m, "type", None) == "oci" and (m.target or "/") == "/" for m in mounts)
    if not has_oci_root:
        return None
    if any(m.target == _RESOLV_CONF for m in mounts):
        return None
    if os.path.islink(_RESOLV_CONF):
        return os.path.realpath(_RESOLV_CONF)
    return _RESOLV_CONF


@dataclass
class BwrapBuilder:
    """Builds complete bwrap command lines from SandboxConfig.

    Usage:
        config = SandboxConfig(name="my-sandbox")
        builder = BwrapBuilder(config)
        cmd = builder.build(["python3", "agent.py", "arg1", "arg2"])
        subprocess.run(cmd)

    The builder does NOT validate the config — it assumes the config
    has already been validated by ConfigLoader. It is a pure consumer
    that produces the final bwrap command line.

    Mount ordering is handled automatically via `build_mounts_order()`,
    which ensures parent directories are always mounted before their
    children, regardless of mount type.
    """

    def __init__(self, config: SandboxConfig) -> None:
        """Initialize the builder.

        Args:
            config: The sandbox configuration (must be a SandboxConfig dataclass).

        Raises:
            ValueError: If config is not a SandboxConfig dataclass.
        """
        if not isinstance(config, SandboxConfig):
            raise ValueError(
                f"Expected SandboxConfig dataclass, got {type(config).__name__}. Use ConfigLoader.load() to obtain a SandboxConfig."
            )
        self._config = config

    @property
    def config(self) -> SandboxConfig:
        """Return the config as-is (no validation, no transformation)."""
        return self._config

    def build(
        self,
        command: list[str],
        socket_mounts: object = None,
        stdio_stub_path: str | None = None,
        secrets: SecretsBundle | None = None,
        quiet: bool = False,
    ) -> list[str]:
        """Build the complete bwrap command line.

        Mounts are ordered via `build_mounts_order()` to ensure that
        parent directories are always mounted before their children,
        regardless of mount type. This prevents bwrap failures due to
        attempting to mount a path before its parent exists.

        Args:
            command: The command and arguments to run inside the sandbox.
            socket_mounts: Runtime socket wiring (the list of
                ``SocketMount`` objects returned by
                :meth:`agent_nook.orchestrator.Orchestrator.socket_mounts`),
                or ``None``. Each mount is bind-mounted into ``/run`` and the
                sandbox's ``STDIO_SOCKET_PATH`` (or numbered) env var is set to
                that path so ``stdio_stub`` can find it.
            stdio_stub_path: Absolute host path to the bundled sandbox-side
                stdio stub, or ``None`` (no bind-mount). When provided, the
                file is bind-mounted at ``/run/stdio_stub.py`` so the
                sandboxed command can run it without knowing where agent-nook
                is installed (the sandbox imports nothing from agent-nook, so
                there is no entry point to resolve).
            secrets: A :class:`agent_nook.sandbox.secret.SecretsBundle`
                returned by :func:`agent_nook.sandbox.secret.prepare_secrets`,
                or ``None`` (no secrets). When provided, each secret is
                read-only bind-mounted at ``/run/secrets/<name>`` inside
                ``/run/secrets`` (created with ``--dir`` unless the config
                already mounts that path). When any secret opts in to env
                exposure, the manifest and the ``secrets_env.py`` wrapper are
                bind-mounted and the wrapper is prepended to the command so
                the secrets are exported before the real command runs.
            quiet: When True, let skopeo stream its per-blob OCI pull progress
                report to the terminal (the run path passes this from the
                global ``-q``/``--quiet`` flag inverted). When False (the
                default), keep the pull silent.

        Returns:
            A list that can be passed directly to subprocess.run().
        """
        args: list[str] = ["bwrap", "--die-with-parent"]

        # --new-session puts the sandbox in a fresh session (prevents TIOCSTI
        # attacks). It is opt-out via SandboxConfig.new_session; the default
        # config and CLI keep it on.
        if self._config.new_session:
            args.append("--new-session")

        # Get mounts in topologically sorted order (parents before children)
        mount_args_list = build_mounts_order(self._config, quiet=quiet)

        for mount_args in mount_args_list:
            args.extend(mount_args)

        # Custom uid / gid (bwrap's --uid / --gid). Requires --unshare-user,
        # which the default config enables. Emitted once, after materialization,
        # so an OCI-image root can honor its own declared USER: for the sentinel
        # the loader substitutes when an OCI root declares no user, substitute
        # the image's resolved user (or root, 0:0, when the image declares
        # none). An explicit CLI/config value is never the sentinel and thus
        # always wins.
        uid = self._config.uid
        gid = self._config.gid
        if OCI_USER_UNRESOLVED in (uid, gid):
            image_user = _oci_resolved_user(self._config.mounts)
            if uid == OCI_USER_UNRESOLVED:
                uid = image_user.uid if image_user is not None else 0
            if gid == OCI_USER_UNRESOLVED:
                gid = image_user.gid if image_user is not None else 0
        if uid is not None:
            args.extend(["--uid", str(uid)])
        if gid is not None:
            args.extend(["--gid", str(gid)])

        # Container images frequently omit /etc/resolv.conf, which breaks DNS
        # resolution and therefore all network use inside the sandbox. When an
        # OCI image is the sandbox root ("/"), bind-mount the host's
        # /etc/resolv.conf read-only so the sandbox inherits the host resolver.
        # Applied after the root mount (its parent) and after every other mount
        # so it takes precedence over any broader /etc mount; skipped when
        # another mount already targets /etc/resolv.conf (an explicit config
        # mount must not be overridden). A symlinked host file is resolved to
        # its real target so the sandbox binds a real file, not a link whose
        # target is absent inside it.
        resolv_source = _resolv_conf_bind_source(self._config.mounts)
        if resolv_source is not None:
            args.extend(["--ro-bind", resolv_source, _RESOLV_CONF])

        # Capabilities
        args.extend(self._config.capabilities.build())

        # Namespaces
        # bwrap uses --unshare-<type> syntax (not --unshare TYPE)
        if self._config.unshare.pid:
            args.extend(["--unshare-pid"])
        if self._config.unshare.uts:
            args.extend(["--unshare-uts"])
        if self._config.unshare.ipc:
            args.extend(["--unshare-ipc"])
        if self._config.unshare.cgroup:
            args.extend(["--unshare-cgroup"])
        if self._config.unshare.user:
            args.extend(["--unshare-user"])
        if self._config.unshare.network:
            args.extend(["--unshare-net"])

        # Hostname
        if self._config.hostname:
            args.extend(["--unshare-uts", "--hostname", self._config.hostname])

        # Unset environment variables
        # unset_vars is a whitespace-separated string: "VAR1 VAR2" or "ALL"
        unset_vars_str = self._config.unset_vars
        if unset_vars_str:
            # Split on any whitespace (handles newlines, spaces, tabs)
            var_names = [v for v in unset_vars_str.split() if v]
            for var_name in var_names:
                if var_name.upper() == "ALL":
                    args.append("--clearenv")
                else:
                    args.extend(["--unsetenv", var_name])

        # Set environment variables
        for key, value in self._config.env_vars.items():
            args.extend(["--setenv", key, str(value)])

        # Ensure a PATH exists so bwrap can resolve bare command names. Emitted
        # after --clearenv/--unsetenv so it survives an explicit env clear. An
        # explicit PATH via env_vars always wins (set above). An OCI image root
        # uses conventional container semantics: a minimal PATH matching the
        # image's own layout (see resolve_root_path), so bare command names
        # resolve inside the image without inheriting the host PATH. A host
        # filesystem root keeps the inherited PATH, injecting a default only
        # when none exists.
        if "PATH" not in self._config.env_vars:
            oci_path = _oci_root_path(self._config.mounts)
            if oci_path is not None:
                args.extend(["--setenv", "PATH", oci_path])
            else:
                unset_parts = self._config.unset_vars.split() if self._config.unset_vars else []
                path_cleared = any(part.upper() == "ALL" for part in unset_parts) or any(
                    part.upper() == "PATH" for part in unset_parts
                )
                if path_cleared or "PATH" not in os.environ:
                    args.extend(["--setenv", "PATH", _DEFAULT_SANDBOX_PATH])

        # Runtime socket mounts: bind each generated host socket into /run and
        # point STDIO_SOCKET_PATH (or its numbered form) at that path.
        for mount in socket_mounts or []:
            args.extend(["--setenv", mount.env_var, mount.run_path])
            args.extend(["--bind", mount.host_path, mount.run_path])

        # Sandbox-side stdio stub: bind the bundled stub into /run so the
        # sandboxed command can run it. The sandbox imports nothing from
        # agent-nook, so there is no entry point to resolve — the plain
        # stdlib file simply travels with the mount.
        if stdio_stub_path:
            args.extend(["--bind", stdio_stub_path, "/run/stdio_stub.py"])

        # Secrets: read-only bind each materialized secret into /run/secrets.
        # /run/secrets must exist before the per-secret targets are applied,
        # so create it with --dir unless the config already mounts that path.
        if secrets is not None:
            if not any(m.target == _SECRETS_DIR for m in self._config.mounts):
                args.extend(["--dir", _SECRETS_DIR])
            for mount in secrets.mounts:
                args.extend(["--ro-bind", mount.host_path, mount.target])

            # Env exposure is opt-in: when any secret exports a variable, the
            # wrapper reads the manifest and exports each var before exec. The
            # wrapper ships without the exec bit, so it is run via an
            # interpreter the sandbox must provide. For an OCI image root the
            # interpreter is picked from the image itself: python3 when present
            # (finer manifest parsing), else a POSIX shell (sh). For a host
            # filesystem root (ro-bind / /) there is no image to inspect, so we
            # keep the long-standing contract of using the host's own python3.
            # When an OCI image has neither python3 nor a shell, secrets cannot
            # be passed down, so fail with a clear error.
            if secrets.needs_env:
                args.extend(["--ro-bind", secrets.manifest_host_path, "/run/agent_nook_secrets.env"])
                interpreter = _oci_interpreter(self._config.mounts) if _has_oci_root(self._config.mounts) else "python3"
                if interpreter == "python3":
                    args.extend(["--bind", secrets.wrapper_host_path, "/run/secrets_env.py"])
                    command = ["python3", "/run/secrets_env.py", *command]
                elif interpreter == "sh":
                    args.extend(["--bind", secrets.shell_wrapper_host_path, "/run/secrets_env.sh"])
                    command = ["sh", "/run/secrets_env.sh", *command]
                else:
                    raise RuntimeError(
                        "cannot pass secrets into the sandbox: the OCI image root has "
                        "neither a python3 nor a POSIX shell (/bin/sh) to run the secrets "
                        "wrapper. Install an interpreter in the image, or drop the "
                        "env-exposed secrets."
                    )

        # Chdir
        if self._config.chdir:
            args.extend(["--chdir", self._config.chdir])

        # Add the actual command
        args.extend(command)

        return args


__all__ = ["BwrapBuilder", "SandboxConfig"]
