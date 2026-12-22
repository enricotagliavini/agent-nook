"""Agent Nook CLI — Main entry point.

Provides a command-line interface for creating and running sandboxed agents.

Usage:
    agent-nook run python3 agent.py arg1 arg2
    agent-nook run --chdir /app echo hello
    agent-nook run -- /bin/ls /tmp
    agent-nook run -- /usr/bin/python3 -c "print(42)"
    agent-nook status            # Shows status of running sandboxes
    agent-nook logs              # Shows recent log output
    agent-nook skills add -g     # Installs the agent-nook skill for AI agents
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

    # skills command: manage the agent-nook skill for AI agents. The skill is
    # generated from the installed CLI (see agent_nook.skills) and installed
    # into the standard skills directories (.agents/skills, symlinked into
    # .claude/skills for Claude Code), like the `hf skills` commands do.
    skills_parser = subparsers.add_parser("skills", help="Manage AI agent skills (install/update/list/remove)")
    skills_subparsers = skills_parser.add_subparsers(dest="skills_command", help="Skill subcommand")

    # skills preview
    skills_subparsers.add_parser("preview", help="Print the generated agent-nook SKILL.md")

    # skills list
    skills_subparsers.add_parser("list", help="List installed agent-nook skills")

    # skills add
    skills_add_parser = skills_subparsers.add_parser("add", help="Install the agent-nook skill for AI agents")
    skills_add_parser.add_argument(
        "name",
        nargs="?",
        default=None,
        metavar="NAME",
        help="Skill to install (default: agent-nook, the only skill agent-nook ships)",
    )
    skills_add_parser.add_argument(
        "--global",
        "-g",
        dest="global_",
        action="store_true",
        help="Install globally (user-level ~/.agents/skills) instead of in the current project directory",
    )
    skills_add_parser.add_argument(
        "--dest",
        metavar="DIR",
        default=None,
        help="Install into a custom skills directory (path); skips the Claude Code symlink",
    )
    skills_add_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing install in the destination",
    )

    # skills update
    skills_update_parser = skills_subparsers.add_parser("update", help="Update installed agent-nook skills")
    skills_update_parser.add_argument(
        "name",
        nargs="?",
        default=None,
        metavar="NAME",
        help="Optional installed skill name to update (default: all managed skills)",
    )
    skills_update_parser.add_argument(
        "--global",
        "-g",
        dest="global_",
        action="store_true",
        help="Use global skills directories instead of the current project",
    )
    skills_update_parser.add_argument(
        "--dest",
        metavar="DIR",
        default=None,
        help="Update skills in a custom skills directory",
    )

    # skills remove
    skills_remove_parser = skills_subparsers.add_parser("remove", help="Remove installed agent-nook skills")
    skills_remove_parser.add_argument(
        "name",
        nargs="?",
        default=None,
        metavar="NAME",
        help="Skill to remove (default: agent-nook)",
    )
    skills_remove_parser.add_argument(
        "--global",
        "-g",
        dest="global_",
        action="store_true",
        help="Remove from global skills directories instead of the current project",
    )
    skills_remove_parser.add_argument(
        "--dest",
        metavar="DIR",
        default=None,
        help="Remove skills from a custom skills directory",
    )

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

    # Hint at installing/updating the agent-nook skill (throttled to once per
    # 24 h, best-effort — never breaks the CLI). Skipped for the `skills`
    # subcommand itself and when --quiet is set.
    if args.subcommand != "skills" and not args.quiet:
        from agent_nook.skills import check_skill_hint

        check_skill_hint()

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
    elif subcommand == "skills":
        return _cmd_skills(args)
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


def _cmd_skills(args: argparse.Namespace) -> int:
    """Handle the `skills` subcommand (preview / list / add / update / remove)."""
    from agent_nook.skills import generator
    from agent_nook.skills import manager

    logger = logging.getLogger("agent_nook")
    command = getattr(args, "skills_command", None)
    if command == "preview":
        print(generator.build_skill_md())
        return 0
    if command == "list":
        return _cmd_skills_list(manager, logger)
    if command == "add":
        return _cmd_skills_add(args, generator, manager, logger)
    if command == "update":
        return _cmd_skills_update(args, generator, manager, logger)
    if command == "remove":
        return _cmd_skills_remove(args, manager, logger)
    logger.error("No skills subcommand specified. Use 'preview', 'list', 'add', 'update', or 'remove'.")
    logger.info("Run 'agent-nook skills --help' for usage.")
    return 1


def _cmd_skills_add(args, generator, manager, logger) -> int:
    """`skills add`: install the agent-nook skill into a skills directory."""
    name = (args.name or manager.SKILL_NAME).strip()
    if name not in manager.KNOWN_SKILLS:
        logger.error("Unknown skill '%s'. Available skills: %s", name, ", ".join(manager.KNOWN_SKILLS))
        return 1

    try:
        roots = manager.resolve_roots(global_=args.global_, dest=Path(args.dest) if args.dest else None)
    except ValueError as e:
        logger.error("%s", e)
        return 1

    content = generator.build_skill_md()
    try:
        skill_dir = manager.install_skill(content, roots[0], force=args.force)
    except FileExistsError as e:
        logger.error("%s", e)
        return 1
    logger.info("Installed '%s' to %s", name, skill_dir)

    # Claude Code only reads .claude/skills: expose the central install there
    # too, unless a custom --dest was used (same behavior as the hf CLI).
    if args.dest is None:
        claude_dir = manager.claude_root(global_=args.global_)
        if claude_dir.expanduser().resolve() == roots[0].expanduser().resolve():
            logger.info("%s already points to %s, skipping symlink.", claude_dir.expanduser(), roots[0])
        else:
            try:
                link_path = manager.create_claude_symlink(claude_dir, skill_dir, force=args.force)
            except FileExistsError as e:
                logger.error("%s", e)
                return 1
            if link_path.is_symlink():
                logger.info("Created symlink: %s", link_path)
            else:
                logger.info("Copied '%s' to %s", name, link_path)

    if not args.global_ and args.dest is None:
        logger.info("Hint: run `agent-nook skills add %s --global` to install the skill globally instead.", name)
    return 0


def _cmd_skills_update(args, generator, manager, logger) -> int:
    """`skills update`: re-sync managed skill installs with the current CLI version."""
    try:
        roots = manager.resolve_update_roots(global_=args.global_, dest=Path(args.dest) if args.dest else None)
    except ValueError as e:
        logger.error("%s", e)
        return 1

    content = generator.build_skill_md()
    try:
        results = manager.update_skills(roots, content, selector=args.name)
    except ValueError as e:
        logger.error("%s", e)
        return 1

    if not results:
        logger.info("No installed skills found.")
        return 0
    for result in results:
        detail = f" ({result.detail})" if result.detail else ""
        logger.info("%s: %s%s", result.name, result.status, detail)
    if not args.global_ and args.dest is None:
        command = f"agent-nook skills update {args.name} --global" if args.name else "agent-nook skills update --global"
        logger.info("Hint: run `%s` to update globally installed skills instead.", command)
    return 0


def _cmd_skills_remove(args, manager, logger) -> int:
    """`skills remove`: remove managed skill installs (and their Claude symlinks)."""
    name = (args.name or manager.SKILL_NAME).strip()
    if name not in manager.KNOWN_SKILLS:
        logger.error("Unknown skill '%s'. Available skills: %s", name, ", ".join(manager.KNOWN_SKILLS))
        return 1

    try:
        roots = manager.resolve_update_roots(global_=args.global_, dest=Path(args.dest) if args.dest else None)
    except ValueError as e:
        logger.error("%s", e)
        return 1

    removed: list[Path] = []
    unmanaged: list[Path] = []
    for root in roots:
        result = manager.remove_skills_in_root(root, name)
        removed.extend(result.removed)
        unmanaged.extend(result.unmanaged)

    if not removed and not unmanaged:
        logger.error("No skill named '%s' installed in the searched directories.", name)
        return 1
    for path in removed:
        logger.info("Removed: %s", path)
    for path in unmanaged:
        logger.warning("Skipped (not managed by agent-nook, remove it manually): %s", path)
    return 0


def _cmd_skills_list(manager, logger) -> int:
    """`skills list`: show installed skills, where they are exposed, and whether they are current."""
    from agent_nook import __version__

    # One row per discovered skill directory; the LOCATIONS column lists every
    # root that exposes it (a central install shows up under both its own root
    # and the Claude symlink root).
    locations = [
        ("project", manager.agents_skills_local()),
        ("project (claude)", manager.claude_skills_local()),
        ("global", manager.agents_skills_global()),
        ("global (claude)", manager.claude_skills_global()),
    ]
    found: dict[Path, set[str]] = {}
    for label, root in locations:
        for skill_dir in manager.iter_skill_dirs([root]):
            found.setdefault(skill_dir, set()).add(label)

    if not found:
        logger.info("No agent-nook skills installed.")
        logger.info("Install one with `agent-nook skills add` (project) or `agent-nook skills add -g` (global).")
        return 0

    logger.info("Installed agent-nook skills:")
    headers = ("NAME", "LOCATIONS", "STATUS")
    rows = []
    for skill_dir in sorted(found, key=lambda d: d.name):
        labels = ", ".join(sorted(found[skill_dir]))
        if not manager.is_managed(skill_dir):
            status = "unmanaged"
        else:
            installed = manager.installed_version(skill_dir)
            if installed is None:
                status = "unmanaged"
            elif installed == __version__:
                status = f"up-to-date (v{installed})"
            else:
                status = f"stale (generated with v{installed})"
        rows.append((skill_dir.name, labels, status))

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


if __name__ == "__main__":
    sys.exit(main())
