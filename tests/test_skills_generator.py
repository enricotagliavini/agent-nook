"""Tests for the SKILL.md generation: placeholder filling and the CLI command reference."""

import argparse

from agent_nook.skills.generator import _format_option
from agent_nook.skills.generator import _format_positional
from agent_nook.skills.generator import build_command_reference
from agent_nook.skills.generator import build_skill_md


def test_build_skill_md_fills_placeholders():
    """The rendered skill carries the version stamp and no unfilled placeholders."""
    from agent_nook import __version__

    content = build_skill_md()

    assert "{{" not in content
    assert f"Generated with `agent-nook v{__version__}`" in content
    # YAML frontmatter is what agent runtimes use to discover the skill.
    assert "\nname: agent-nook\n" in content


def test_command_reference_covers_the_cli_tree():
    """Every subcommand (including nested ones) appears with its flags."""
    reference = build_command_reference()

    for command in (
        "agent-nook run",
        "agent-nook status",
        "agent-nook logs",
        "agent-nook list",
        "agent-nook image pull",
        "agent-nook image list",
        "agent-nook image rm",
        "agent-nook skills preview",
        "agent-nook skills list",
        "agent-nook skills add",
        "agent-nook skills update",
        "agent-nook skills remove",
    ):
        assert f"`{command}" in reference, command
    # Value-taking flags render as `--flag VALUE`; flags stand alone.
    assert "--global" in reference
    assert "--dest DIR" in reference
    assert "--force" in reference


def test_format_option_skips_help_and_separates_flags_from_values():
    """--help/--version are never listed; store_true flags stand alone, value flags show their metavar."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--help", action="store_true")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dest", metavar="DIR")
    actions = {action.option_strings[0]: action for action in parser._actions}

    assert _format_option(actions["--help"]) is None
    assert _format_option(actions["--version"]) is None
    assert _format_option(actions["--force"]) == "--force"
    assert _format_option(actions["--dest"]) == "--dest DIR"


def test_format_positional_renders_nargs():
    """Positionals render like the usage line: required bare, optional bracketed, `*`/REMAINDER expanded."""
    parser = argparse.ArgumentParser()
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    parser.add_argument("rest", nargs="*")
    parser.add_argument("opt", nargs="?")
    parser.add_argument("req")
    actions = {action.dest: action for action in parser._actions}

    assert _format_positional(actions["cmd"]) == "CMD"
    assert _format_positional(actions["rest"]) == "[REST...]"
    assert _format_positional(actions["opt"]) == "[OPT]"
    assert _format_positional(actions["req"]) == "REQ"