"""Tests for the ``agent-nook run`` subcommand argument parsing.

These exercise ``_build_parser().parse_args(...)`` directly (no CLI execution),
so they verify the argument surface without needing bwrap / skopeo or the
installed binary.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agent_nook.__main__ import _build_parser


@pytest.fixture
def parser():
    """A freshly built agent-nook parser."""
    return _build_parser()


def test_run_quiet_flag(parser):
    """`run --quiet CMD` sets run_quiet so skopeo pull progress is suppressed."""
    args = parser.parse_args(["run", "--quiet", "echo", "hi"])
    assert args.subcommand == "run"
    assert args.run_quiet is True
    # The dedicated flag must not collide with the global -q's `quiet` dest.
    assert args.quiet is False
    # REMAINDER still captures the command verbatim.
    assert args.command == ["echo", "hi"]


def test_run_quiet_default(parser):
    """`run CMD` shows pull progress by default (run_quiet False)."""
    args = parser.parse_args(["run", "echo", "hi"])
    assert args.run_quiet is False
    assert args.command == ["echo", "hi"]


def test_global_quiet_run(parser):
    """The global `-q run CMD` sets `quiet` (also suppresses pull progress)."""
    args = parser.parse_args(["-q", "run", "echo", "hi"])
    assert args.quiet is True
    assert args.run_quiet is False
    assert args.command == ["echo", "hi"]
