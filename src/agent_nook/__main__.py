"""Agent Nook CLI — Main entry point.

Provides a command-line interface for creating and running sandboxed agents.

Usage:
    agent-nook run python3 agent.py arg1 arg2
    agent-nook run --chdir /app echo hello
    agent-nook run -- /bin/ls /tmp
    agent-nook run -- /usr/bin/python3 -c "print(42)"
    agent-nook status            # Shows status of running sandboxes
    agent-nook logs              # Shows recent log output
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path

from agent_nook import __version__


class _OverlayOpAction(argparse.Action):
    """Record overlay flags in command-line order.

    argparse stores each flag's occurrences in a per-flag list, losing the
    interleaving order between flags. Bubblewrap's overlay semantics are
    positional: an ``--overlay-src`` applies to the next overlay flag that
    follows it on the command line. This action therefore records every
    overlay flag as an ``(op, value)`` pair in the order typed into
    ``namespace._overlay_ops``. ``ConfigLoader._merge_cli_overrides``
    consumes that list.
    """

    def __init__(self, op: str, option_strings, **kwargs) -> None:
        kwargs["dest"] = argparse.SUPPRESS
        kwargs["default"] = argparse.SUPPRESS
        super().__init__(option_strings=option_strings, **kwargs)
        self.op = op

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        ops = getattr(namespace, "_overlay_ops", None)
        if ops is None:
            ops = []
            namespace._overlay_ops = ops
        ops.append((self.op, values))


def _auto_init() -> None:
    """Automatically initialize configuration and directories on first run.

    This ensures that the required directories exist before any command is run:
    - ~/.config/agent-nook/ (config)
    - ~/.local/state/agent-nook/ (state, logs)

    It also copies the bundled default config file if it doesn't exist.
    """
    from agent_nook.config import copy_bundled_config
    from agent_nook.config import get_config_path
    from agent_nook.utils.directories import ensure_directories
    from agent_nook.utils.logger import get_log_directory

    logger = logging.getLogger("agent_nook")

    # Ensure directories exist using XDG-compliant paths
    # This respects XDG_CONFIG_HOME and XDG_STATE_HOME environment variables
    config_dir = Path(get_config_path()).parent
    xdg_state_logs = Path(get_log_directory())

    ensure_directories([config_dir, xdg_state_logs])
    logger.debug("Ensured directories exist")

    # Copy bundled config if user config doesn't exist
    bundled_config_path = Path(__file__).parent / "config" / "sandbox.yaml"
    if bundled_config_path.exists():
        if not Path(get_config_path()).exists():
            copy_bundled_config(bundled_config_path)
            logger.debug("Copied bundled config to user config dir")


def _setup_logging(level: str) -> None:
    """Initialize logging at startup.

    This must be called early in the application lifecycle,
    before importing modules that use the logger.

    Args:
        level: Log level as string (DEBUG, INFO, WARNING, ERROR, CRITICAL).
    """
    from agent_nook.utils.logger import main_logger

    logger = main_logger("agent_nook", level=level)
    logger.debug("Logger initialized")


def _build_parser() -> argparse.ArgumentParser:
    """Build the agent-nook argument parser (extracted for testability)."""
    parser = argparse.ArgumentParser(
        prog="agent-nook",
        description="A lightweight bwrap sandbox for AI agents",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    level_group = parser.add_mutually_exclusive_group()
    level_group.add_argument("-v", "--verbose", action="store_true", help="Enable verbose output (DEBUG logging)")
    level_group.add_argument("-q", "--quiet", action="store_true", help="Suppress non-error output (WARNING logging)")

    subparsers = parser.add_subparsers(dest="subcommand", help="Available commands")

    # run command
    run_parser = subparsers.add_parser("run", help="Run a command in a sandbox")
    # Use REMAINDER so that -c, --foo, etc. inside the command are not parsed
    # as agent-nook options. Pass everything after first arg through to the sandbox.
    run_parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        metavar="CMD [ARGS...]",
        help="Command to execute in the sandbox (e.g. 'python3 agent.py')",
    )
    run_parser.add_argument(
        "--quiet",
        dest="run_quiet",
        action="store_true",
        help="Suppress skopeo's per-blob pull progress report (shown by default)",
    )
    run_parser.add_argument(
        "--config",
        default=None,
        help="Override config file path (default: ~/.config/agent-nook/sandbox.yaml)",
    )
    run_parser.add_argument("--chdir", metavar="DIR", help="Change working directory in sandbox (overrides config)")
    run_parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Maximum execution time in seconds (overrides config)",
    )
    run_parser.add_argument(
        "--cap-add",
        action="append",
        default=[],
        metavar="CAP",
        help="Add capability (e.g. 'CAP_NET_BIND_SERVICE', repeat for multiple)",
    )
    run_parser.add_argument(
        "--cap-drop", action="append", default=[], metavar="CAP", help="Drop capability (e.g. 'CAP_SYS_ADMIN', repeat for multiple)"
    )
    run_parser.add_argument(
        "--unshare", action="append", default=[], metavar="NS", help="Unshare namespace (e.g. 'pid,uts', repeat for multiple)"
    )
    run_parser.add_argument(
        "--bind", action="append", default=[], metavar="SRC:DEST", help="Bind mount host SRC to sandbox DEST (repeat for multiple)"
    )
    run_parser.add_argument(
        "--ro-bind",
        action="append",
        default=[],
        metavar="SRC:DEST",
        help="Read-only bind mount host SRC to sandbox DEST (repeat for multiple)",
    )
    run_parser.add_argument(
        "--bind-try",
        action="append",
        default=[],
        metavar="SRC:DEST",
        help="Bind mount host SRC to sandbox DEST, skipping the mount if SRC does not exist (repeat for multiple)",
    )
    run_parser.add_argument(
        "--ro-bind-try",
        action="append",
        default=[],
        metavar="SRC:DEST",
        help="Read-only bind mount host SRC to sandbox DEST, skipping the mount if SRC does not exist (repeat for multiple)",
    )
    run_parser.add_argument(
        "--oci-image",
        default=None,
        metavar="REF",
        help="OCI image used as the sandbox root (REF: docker://, oci:, or file:); materialized read-only with a writable overlay. Set platform/persist in config, override pull with --pull.",
    )
    run_parser.add_argument(
        "--pull",
        choices=["never", "newer"],
        default=None,
        metavar="POLICY",
        help="Pull policy for oci mounts: never (use cache only) or newer (auto-pull when the image digest changed; overrides config)",
    )
    run_parser.add_argument(
        "--overlay-src",
        action=_OverlayOpAction,
        op="overlay-src",
        metavar="SRC",
        help="Lower layer for the following --overlay/--ro-overlay/--tmp-overlay (repeat for multiple)",
    )
    run_parser.add_argument(
        "--overlay",
        action=_OverlayOpAction,
        op="overlay",
        metavar="SRC:WORKDIR:DEST",
        help="Writable overlayfs mount: reads prefer SRC then the preceding --overlay-src layers, writes go to SRC (repeat for multiple)",
    )
    run_parser.add_argument(
        "--ro-overlay",
        action=_OverlayOpAction,
        op="ro-overlay",
        metavar="DEST",
        help="Read-only overlayfs mount from at least two preceding --overlay-src layers (repeat for multiple)",
    )
    run_parser.add_argument(
        "--tmp-overlay",
        action=_OverlayOpAction,
        op="tmp-overlay",
        metavar="DEST",
        help="Overlayfs mount from preceding --overlay-src layers with non-persistent writes (repeat for multiple)",
    )
    run_parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Set environment variable (e.g. 'KEY=value', repeat for multiple)",
    )
    run_parser.add_argument(
        "--unset-env", action="append", default=[], metavar="KEY", help="Unset environment variable (repeat for multiple)"
    )
    run_parser.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="NAME=SOURCE",
        help="Add a secret from a host file (NAME=/path) or a host command (NAME=cmd:ARGS); the command's stdout becomes the secret, minus one trailing newline (repeat for multiple)",
    )
    run_parser.add_argument(
        "--secret-env",
        action="append",
        default=[],
        metavar="NAME=VAR",
        help="Export a --secret inside the sandbox as the env var VAR (opt-in; without it the secret is file-only) (repeat for multiple)",
    )
    run_parser.add_argument("--hostname", metavar="HOSTNAME", help="Set sandbox hostname")
    run_parser.add_argument(
        "--uid", type=int, metavar="UID", help="Run the sandbox as this uid instead of the host user (requires --unshare-user)"
    )
    run_parser.add_argument(
        "--gid", type=int, metavar="GID", help="Run the sandbox as this gid instead of the host group (requires --unshare-user)"
    )
    run_parser.add_argument(
        "--new-session", action="store_true", default=True, help="Create new session (prevents TIOCSTI attacks, default: on)"
    )
    run_parser.add_argument(
        "--no-new-session", action="store_false", dest="new_session", help="Don't create new session (allows TIOCSTI)"
    )
    run_parser.add_argument("--caps", action="append", default=[], help="Additional capabilities to add (repeat for multiple)")
    run_parser.add_argument("--drop-caps", action="append", default=[], help="Additional capabilities to drop (repeat for multiple)")
    run_parser.add_argument(
        "--die-with-parent", action="store_true", default=True, help="Kill sandbox child when parent dies (default: on)"
    )
    run_parser.add_argument(
        "--no-die-with-parent", action="store_false", dest="die_with_parent", help="Keep sandbox alive after parent exits"
    )

    # status command
    status_parser = subparsers.add_parser("status", help="Show sandbox status")
    status_parser.add_argument("--verbose", "-v", action="store_true", help="Show detailed information")

    # logs command
    logs_parser = subparsers.add_parser("logs", help="Show recent logs")
    logs_parser.add_argument("--tail", "-n", type=int, default=50, help="Number of lines to show (default: 50)")
    logs_parser.add_argument("-f", "-F", "--follow", action="store_true", help="Follow log output (like tail -F)")

    # list command
    list_parser = subparsers.add_parser("list", help="List available sandboxes")
    list_parser.add_argument("--verbose", "-v", action="store_true", help="Show details")

    # image command: local OCI image store management (pull / list / rm). These
    # operate on the shared cache that `run --oci-image` materializes into.
    image_parser = subparsers.add_parser("image", help="Manage local OCI images (pull/list/rm)")
    image_subparsers = image_parser.add_subparsers(dest="image_command", help="Image subcommand")

    # image pull
    image_pull_parser = image_subparsers.add_parser("pull", help="Pull/update an image into the local cache")
    image_pull_parser.add_argument("oci_uri", metavar="OCI_URI", help="OCI reference (docker://, oci:, or file:)")
    image_pull_parser.add_argument(
        "--policy",
        choices=["never", "newer", "always"],
        default="newer",
        metavar="POLICY",
        help="Pull policy: never (use cache, error if uncached), newer (default; pull only when the digest changed), always (always pull)",
    )
    image_pull_parser.add_argument(
        "--name",
        metavar="IMAGE_NAME",
        default=None,
        help="Folder name for the image (else inferred from the URI as its sanitized reference)",
    )
    image_pull_parser.add_argument(
        "--quiet",
        dest="pull_quiet",
        action="store_true",
        help="Suppress skopeo's per-blob pull progress report (shown by default)",
    )

    # image list
    image_subparsers.add_parser("list", help="List cached images")

    # image rm
    image_rm_parser = image_subparsers.add_parser("rm", help="Remove an image from the local cache")
    image_rm_parser.add_argument("image_name", metavar="IMAGE_NAME", help="Image name (folder) or reference to remove")

    return parser


def main() -> int:
    """Main entry point."""
    parser = _build_parser()
    args = parser.parse_args()

    if args.subcommand is None:
        parser.print_help()
        return 0

    # Initialize logging early, before any modules are imported
    level = "DEBUG" if args.verbose else "WARNING" if args.quiet else "INFO"
    _setup_logging(level)

    # Auto-initialize configuration and directories
    _auto_init()

    try:
        return _dispatch_command(args)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    except SystemExit as e:
        return e.code if e.code is not None else 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def _dispatch_command(args: argparse.Namespace) -> int:
    """Dispatch to the appropriate command handler."""
    subcommand = args.subcommand if hasattr(args, "subcommand") else args.command
    if subcommand == "run":
        return _cmd_run(args)
    elif subcommand == "status":
        return _cmd_status(args)
    elif subcommand == "logs":
        return _cmd_logs(args)
    elif subcommand == "list":
        return _cmd_list(args)
    elif subcommand == "image":
        return _cmd_image(args)
    else:
        print(f"Unknown command: {subcommand}", file=sys.stderr)
        return 1


def _cmd_run(args: argparse.Namespace) -> int:
    """Run a command inside a sandbox."""
    from agent_nook.config.loader import ConfigLoader
    from agent_nook.config.loader import ConfigValidationError
    from agent_nook.sandbox import BwrapSandbox
    from agent_nook.utils.commands import short_command

    # Logging is already initialized by _setup_logging()
    logger = logging.getLogger("agent_nook")

    # Unified config loading: handles file resolution, validation, overrides, and construction.
    # This must run before the "Running command" line so the sandbox name (from the config's
    # `name` field) is available: set_sandbox_name tags the logger with it, and short_command
    # renders the command for the line.
    try:
        config_loader = ConfigLoader(None)  # Let load_with_overrides resolve the path
        config = config_loader.load_with_overrides(args)
        from agent_nook.utils.logger import set_sandbox_name

        set_sandbox_name(config.name)
    except FileNotFoundError as e:
        logger.error("Config file not found: %s", e)
        return 1
    except ConfigValidationError as e:
        logger.error("Configuration validation failed: %s", e)
        return 1
    except RuntimeError as e:
        logger.error("Failed to load config: %s", e)
        return 1

    # Build the command from positional args
    command: list[str] = args.command if args.command else []
    if not command:
        print("error: no command specified. Use 'agent-nook run <command>'", file=sys.stderr)
        return 1

    logger.info("Agent Nook v%s — Running command %s", __version__, short_command(command))

    logger.debug("Executing: %s", " ".join(command))

    # Run the command in the sandbox using the unified API
    try:
        # Show skopeo's per-blob pull progress by default; suppress it when the
        # `run --quiet` flag or the global `-q/--quiet` flag is set.
        quiet = args.run_quiet or getattr(args, "quiet", False)
        result = BwrapSandbox(config, quiet=quiet).run(command)
        if result.success:
            logger.info("✓ Sandbox executed successfully")
            return 0
        else:
            logger.error("✗ Sandbox execution failed with return code %d", result.return_code)
            return result.return_code or 1
    except RuntimeError as e:
        logger.error("Bubblewrap error: %s", e)
        return 1
    except subprocess.TimeoutExpired:
        logger.error("Sandbox execution timed out after %s seconds", config.timeout)
        return 1
    except Exception:
        logger.exception("Unexpected error")
        return 1


def _cmd_status(args: argparse.Namespace) -> int:
    """Display agent-nook status."""
    from agent_nook.config import get_config_path
    from agent_nook.utils.logger import get_log_file_path
    from agent_nook.utils.logger import get_state_dir

    logger = logging.getLogger("agent_nook")
    logger.info("Agent Nook Status")
    logger.info("=" * 40)

    try:
        result = subprocess.run(["bwrap", "--version"], capture_output=True, text=True, timeout=5, check=False)
        if result.returncode == 0:
            logger.info("  Bubblewrap version: %s", result.stdout.strip())
        else:
            logger.warning("  Bubblewrap not found on PATH")
    except FileNotFoundError:
        logger.warning("  Bubblewrap not found")

    config_path = get_config_path()

    if os.path.exists(config_path):
        logger.info("  Config: %s (found)", config_path)
    else:
        logger.info("  Config: %s (not found)", config_path)

    state_path = get_state_dir()

    if os.path.exists(state_path):
        logger.info("  State: %s (found)", state_path)
        log_path = get_log_file_path()
        if os.path.exists(log_path):
            logger.info("  Logs: %s (%d KB)", log_path, os.path.getsize(log_path) / 1024)
    else:
        logger.info("  State: %s (not found)", state_path)

    logger.info("")
    logger.info("Commands:")
    logger.info("  agent-nook run python3 agent.py")
    logger.info("  agent-nook logs")
    logger.info("  agent-nook list")

    return 0


def _cmd_logs(args: argparse.Namespace) -> int:
    """Show recent logs, optionally following them live (like tail -F)."""
    from agent_nook.utils.logger import get_log_file_path

    logger = logging.getLogger("agent_nook")

    log_file = get_log_file_path()

    if args.follow:
        # tail -F (--follow=name --retry) reopens the file after log rotation
        # and waits if it does not exist yet, so this can be started before
        # any sandbox has run.
        try:
            proc = subprocess.Popen(["tail", "-n", str(args.tail), "-F", log_file])
        except FileNotFoundError:
            logger.error("tail command not found; cannot follow logs")
            return 1
        try:
            returncode = proc.wait()
        except KeyboardInterrupt:
            # In a terminal, Ctrl+C reaches both processes; the kill covers
            # the case where only this process received the signal.
            proc.kill()
            proc.wait()
            raise  # main() converts this to exit code 130
        return returncode or 0

    if not os.path.exists(log_file):
        logger.info("No log file found yet.")
        return 0

    try:
        result = subprocess.run(["tail", "-n", str(args.tail), log_file], check=False)
    except FileNotFoundError:
        logger.error("tail command not found; cannot show logs")
        return 1
    return result.returncode or 0


def _cmd_list(args: argparse.Namespace) -> int:
    """List available sandboxes (placeholder)."""
    logger = logging.getLogger("agent_nook")
    logger.info("Agent Nook — Available Sandboxes")
    logger.info("=" * 40)
    logger.info("No custom sandboxes configured.")
    logger.info("")
    logger.info("Create a sandbox by editing ~/.config/agent-nook/sandbox.yaml")
    logger.info("or by adding entries to the --mounts option.")

    return 0


def _cmd_image(args: argparse.Namespace) -> int:
    """Handle the `image` subcommand (pull / list / rm) against the shared cache."""
    from agent_nook.sandbox import oci

    logger = logging.getLogger("agent_nook")
    command = getattr(args, "image_command", None)
    if command == "pull":
        return _cmd_image_pull(args, oci, logger)
    if command == "list":
        return _cmd_image_list(args, oci, logger)
    if command == "rm":
        return _cmd_image_rm(args, oci, logger)
    logger.error("No image subcommand specified. Use 'pull', 'list', or 'rm'.")
    logger.info("Run 'agent-nook image --help' for usage.")
    return 1


def _cmd_image_pull(args, oci, logger) -> int:
    """`image pull`: pull/update an image into the local cache."""
    # Show skopeo's per-blob pull progress by default; suppress it when the
    # `image pull --quiet` flag or the global `-q/--quiet` flag is set.
    quiet = args.pull_quiet or getattr(args, "quiet", False)
    try:
        result = oci.pull_image(args.oci_uri, name=args.name, policy=args.policy, quiet=quiet)
    except oci.OCIError as exc:
        logger.error("Failed to pull image: %s", exc)
        return 1
    if result.action == "pulled":
        logger.info("Pulled %s -> %s (digest %s)", result.reference, result.image_dir, result.digest)
    else:
        logger.info("Image already up to date: %s (digest %s)", result.reference, result.digest)
    return 0


def _cmd_image_list(args, oci, logger) -> int:
    """`image list`: list every cached image."""
    try:
        records = oci.list_images()
    except Exception:
        logger.exception("Failed to list images")
        return 1
    if not records:
        logger.info("No images cached.")
        return 0
    logger.info("Cached images (%d):", len(records))

    headers = ("NAME", "REFERENCE", "UPDATED")
    rows = [(record.name, record.reference or "-", record.updated_at or "-") for record in records]
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def format_row(cells) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)).rstrip()

    logger.info(format_row(headers))
    for row in rows:
        logger.info(format_row(row))
    return 0


def _cmd_image_rm(args, oci, logger) -> int:
    """`image rm`: remove an image from the local cache (name-first, non-interactive)."""
    removed = oci.remove_image(name=args.image_name)
    if removed is None:
        logger.error("No image named '%s' found.", args.image_name)
        return 1
    logger.info("Removed image: %s (%s)", args.image_name, removed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
