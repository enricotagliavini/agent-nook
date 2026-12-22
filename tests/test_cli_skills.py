"""Tests for the ``skills`` CLI handlers (preview / list / add / update / remove).

Exercises ``_cmd_skills`` directly (no CLI execution), so no bwrap / skopeo or
installed binary is needed. CWD, HOME and CLAUDE_CONFIG_DIR are isolated so
project- and global-level installs never touch the real home directory.
"""

import argparse
import logging

import pytest

from agent_nook.__main__ import _cmd_skills
from agent_nook.skills.manager import MANAGED_MARKER_FILENAME
from agent_nook.utils.logger import main_logger


@pytest.fixture
def project_dir(monkeypatch, tmp_path):
    """Isolate CWD, HOME, the Claude config dir and the state dir for one test."""
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("AGENT_NOOK_DISABLE_SKILL_HINT", raising=False)
    return tmp_path


def _run_skills(capsys, monkeypatch, tmp_path, **overrides) -> int:
    """Run ``_cmd_skills`` with the given overrides and return its exit code.

    The logger is configured inside the call (not a fixture) so its stream
    handler binds to capsys's stdout, which is only the active stream during
    the test body.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    logger = logging.getLogger("agent_nook")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    main_logger(level="INFO")

    args = argparse.Namespace(skills_command=None, name=None, global_=False, dest=None, force=False)
    for key, value in overrides.items():
        setattr(args, key, value)
    return _cmd_skills(args)


def test_skills_add_installs_central_dir_and_claude_symlink(project_dir, capsys, monkeypatch):
    """`skills add` writes .agents/skills/agent-nook and symlinks it into .claude/skills."""
    rc = _run_skills(capsys, monkeypatch, project_dir, skills_command="add")

    assert rc == 0
    skill_md = project_dir / ".agents/skills/agent-nook/SKILL.md"
    assert skill_md.exists()
    assert (project_dir / ".agents/skills/agent-nook" / MANAGED_MARKER_FILENAME).exists()
    link = project_dir / ".claude/skills/agent-nook"
    assert link.is_symlink()
    assert link.resolve() == skill_md.parent.resolve()

    out = capsys.readouterr().out
    assert "Installed 'agent-nook'" in out
    assert "Created symlink" in out
    assert "--global" in out  # hint about the global install


def test_skills_add_global_uses_home_dirs(project_dir, capsys, monkeypatch):
    """`-g` installs under HOME/.agents/skills and symlinks into HOME/.claude/skills."""
    rc = _run_skills(capsys, monkeypatch, project_dir, skills_command="add", global_=True)

    assert rc == 0
    assert (project_dir / "home/.agents/skills/agent-nook/SKILL.md").exists()
    assert (project_dir / "home/.claude/skills/agent-nook").is_symlink()
    # Nothing landed in the project directory.
    assert not (project_dir / ".agents").exists()


def test_skills_add_dest_skips_claude_symlink(project_dir, capsys, monkeypatch):
    """A custom --dest installs there only; no Claude symlink is created."""
    dest = project_dir / "custom-skills"

    rc = _run_skills(capsys, monkeypatch, project_dir, skills_command="add", dest=str(dest))

    assert rc == 0
    assert (dest / "agent-nook/SKILL.md").exists()
    assert not (project_dir / ".claude").exists()


def test_skills_add_refuses_existing_install_unless_forced(project_dir, capsys, monkeypatch):
    """A second `add` fails with a --force hint; --force overwrites."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add") == 0

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add") == 1
    assert "Re-run with --force" in capsys.readouterr().out

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add", force=True) == 0


def test_skills_add_rejects_unknown_skill_and_bad_flag_combo(project_dir, capsys, monkeypatch):
    """Unknown skill names and --dest+--global are rejected with a clear error."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add", name="foo") == 1
    assert "Unknown skill 'foo'" in capsys.readouterr().out

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add", global_=True, dest=str(project_dir / "x")) == 1
    assert "--dest cannot be combined with --global" in capsys.readouterr().out


def test_skills_update_then_remove_roundtrip(project_dir, capsys, monkeypatch):
    """add → update (up_to_date) → remove (central dir + symlink gone) → remove again fails."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add") == 0

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="update") == 0
    assert "agent-nook: up_to_date" in capsys.readouterr().out

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="remove") == 0
    assert not (project_dir / ".agents/skills/agent-nook").exists()
    assert not (project_dir / ".claude/skills/agent-nook").exists()

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="remove") == 1
    assert "No skill named" in capsys.readouterr().out


def test_skills_update_selector_must_match_an_install(project_dir, capsys, monkeypatch):
    """A selector matching nothing is an error, not a silent no-op."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add") == 0

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="update", name="nope") == 1
    assert "No installed skill matches 'nope'" in capsys.readouterr().out


def test_skills_list_shows_locations_and_status(project_dir, capsys, monkeypatch):
    """list shows one row per skill dir: locations, and managed/stale/unmanaged status."""
    from agent_nook import __version__

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="add") == 0
    # A user-placed dir without the managed marker shows up as unmanaged.
    other = project_dir / ".agents/skills/my-skill"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("user-placed", encoding="utf-8")

    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="list") == 0

    out = capsys.readouterr().out
    assert "NAME" in out and "LOCATIONS" in out and "STATUS" in out
    assert f"up-to-date (v{__version__})" in out
    assert "my-skill" in out
    assert "unmanaged" in out


def test_skills_list_with_nothing_installed(project_dir, capsys, monkeypatch):
    """With no installs, list points at the install commands instead of failing."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="list") == 0

    out = capsys.readouterr().out
    assert "No agent-nook skills installed." in out
    assert "skills add" in out


def test_skills_preview_prints_the_generated_skill(project_dir, capsys, monkeypatch):
    """preview prints the fully rendered SKILL.md (frontmatter first, no placeholders)."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command="preview") == 0

    out = capsys.readouterr().out
    assert out.startswith("---\nname: agent-nook\n")
    assert "{{" not in out


def test_skills_without_subcommand_errors(project_dir, capsys, monkeypatch):
    """`skills` on its own explains the available subcommands."""
    assert _run_skills(capsys, monkeypatch, project_dir, skills_command=None) == 1
    assert "No skills subcommand" in capsys.readouterr().out