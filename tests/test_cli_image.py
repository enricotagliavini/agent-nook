"""Tests for the ``agent-nook image`` subcommand argument parsing.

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


def test_image_list_parses(parser):
    """`image list` parses to the list subcommand with no extra args."""
    args = parser.parse_args(["image", "list"])
    assert args.subcommand == "image"
    assert args.image_command == "list"


def test_image_pull_parses_uri_policy_name(parser):
    """`image pull --policy never --name myimg <uri>` parses all three."""
    args = parser.parse_args(["image", "pull", "--policy", "never", "--name", "myimg", "docker://alpine:3.19"])
    assert args.image_command == "pull"
    assert args.oci_uri == "docker://alpine:3.19"
    assert args.policy == "never"
    assert args.name == "myimg"


def test_image_pull_defaults(parser):
    """`image pull <uri>` defaults policy to newer and name to None."""
    args = parser.parse_args(["image", "pull", "ubuntu:24.04"])
    assert args.image_command == "pull"
    assert args.policy == "newer"
    assert args.name is None
    assert args.oci_uri == "ubuntu:24.04"
    # Pull progress is shown by default: pull_quiet defaults to False.
    assert args.pull_quiet is False


def test_image_pull_quiet_flag(parser):
    """`image pull --quiet <uri>` sets pull_quiet so skopeo stays silent."""
    args = parser.parse_args(["image", "pull", "--quiet", "docker://alpine:3.19"])
    assert args.image_command == "pull"
    assert args.pull_quiet is True


def test_global_quiet_flag_sets_quiet(parser):
    """The global `-q/--quiet` sets `quiet` (also suppresses pull progress)."""
    args = parser.parse_args(["-q", "image", "pull", "docker://alpine:3.19"])
    assert args.quiet is True


def test_image_rm_parses(parser):
    """`image rm <name>` parses to the rm subcommand with the name."""
    args = parser.parse_args(["image", "rm", "alpine_3_19"])
    assert args.image_command == "rm"
    assert args.image_name == "alpine_3_19"


def test_image_no_subcommand(parser):
    """`image` with no subcommand leaves image_command None."""
    args = parser.parse_args(["image"])
    assert args.subcommand == "image"
    assert args.image_command is None


def test_image_pull_invalid_policy_rejected(parser):
    """An invalid --policy is rejected by argparse (exit code 2)."""
    with pytest.raises(SystemExit):
        parser.parse_args(["image", "pull", "--policy", "bogus", "docker://alpine:3.19"])
