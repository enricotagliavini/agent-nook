"""Tests for the skill install/update/remove machinery and the startup hint.

HOME, CLAUDE_CONFIG_DIR and the CWD are isolated per test: the global skill
locations are ``~``-based and the project ones are CWD-relative, so without
isolation a test would touch the real home directory.
"""

import os
import shutil
from pathlib import Path

import pytest

from agent_nook.skills.manager import KNOWN_SKILLS
from agent_nook.skills.manager import MANAGED_MARKER_FILENAME
from agent_nook.skills.manager import SKILL_NAME
from agent_nook.skills.manager import _check_skill_hint
from agent_nook.skills.manager import create_claude_symlink
from agent_nook.skills.manager import install_skill
from agent_nook.skills.manager import installed_version
from agent_nook.skills.manager import is_managed
from agent_nook.skills.manager import iter_skill_dirs
from agent_nook.skills.manager import remove_skills_in_root
from agent_nook.skills.manager import resolve_roots
from agent_nook.skills.manager import update_skills


@pytest.fixture
def isolated_home(monkeypatch, tmp_path):
    """Point HOME, the Claude config and the state dir at temp locations."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("AGENT_NOOK_DISABLE_SKILL_HINT", raising=False)
    return home


def test_install_skill_creates_managed_dir_and_refuses_clobber(isolated_home, tmp_path):
    """Install writes SKILL.md + the managed marker; a second install needs --force."""
    root = tmp_path / "skills"

    skill_dir = install_skill("content-v1", root)

    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8") == "content-v1"
    assert (skill_dir / MANAGED_MARKER_FILENAME).exists()
    assert is_managed(skill_dir)

    with pytest.raises(FileExistsError):
        install_skill("content-v2", root)

    install_skill("content-v2", root, force=True)
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8") == "content-v2"


def test_update_skills_rewrites_managed_and_reports_unmanaged(isolated_home, tmp_path):
    """Managed dirs are re-synced; user-placed dirs are reported and left alone."""
    root = tmp_path / "skills"
    managed = install_skill("old", root)
    unmanaged = root / "my-skill"
    unmanaged.mkdir()
    (unmanaged / "SKILL.md").write_text("mine", encoding="utf-8")

    results = update_skills([root], "new")

    by_name = {result.name: result for result in results}
    assert by_name[SKILL_NAME].status == "up_to_date"
    assert (managed / "SKILL.md").read_text(encoding="utf-8") == "new"
    assert by_name["my-skill"].status == "unmanaged"
    assert (unmanaged / "SKILL.md").read_text(encoding="utf-8") == "mine"

    # A selector that matches nothing is an error, not a silent no-op.
    with pytest.raises(ValueError):
        update_skills([root], "new", selector="nope")


def test_remove_skills_in_root_handles_symlinks_managed_and_unmanaged(isolated_home, tmp_path):
    """Symlinks are unlinked, managed dirs removed, unmanaged dirs left alone."""
    central = tmp_path / "central"
    skill_dir = install_skill("content", central)
    claude_dir = tmp_path / "claude-skills"
    claude_dir.mkdir()
    (claude_dir / SKILL_NAME).symlink_to(skill_dir)
    unmanaged_root = tmp_path / "unmanaged-root"
    unmanaged_root.mkdir()
    unmanaged_dir = unmanaged_root / SKILL_NAME
    unmanaged_dir.mkdir()

    result = remove_skills_in_root(central, SKILL_NAME)
    assert result.removed == [skill_dir]
    assert not skill_dir.exists()

    # The symlink is unlinked, not followed: the central install is gone anyway.
    result = remove_skills_in_root(claude_dir, SKILL_NAME)
    assert result.removed == [claude_dir / SKILL_NAME]
    assert not (claude_dir / SKILL_NAME).exists()

    result = remove_skills_in_root(unmanaged_root, SKILL_NAME)
    assert result.removed == []
    assert result.unmanaged == [unmanaged_dir]
    assert unmanaged_dir.exists()


def test_create_claude_symlink_links_relatively_and_force_replaces(isolated_home, tmp_path):
    """A relative symlink is created; without --force an existing link raises."""
    central = tmp_path / "central"
    skill_dir = install_skill("content", central)
    claude_dir = tmp_path / "claude"

    link = create_claude_symlink(claude_dir, skill_dir, force=False)

    assert link.is_symlink()
    assert link.resolve() == skill_dir
    # Relative target: the link keeps working if the project directory moves.
    assert not os.path.isabs(str(link.readlink()))

    with pytest.raises(FileExistsError):
        create_claude_symlink(claude_dir, skill_dir, force=False)

    create_claude_symlink(claude_dir, skill_dir, force=True)
    assert link.is_symlink()


def test_resolve_roots_rejects_dest_with_global(isolated_home, tmp_path):
    """--dest and --global are mutually exclusive; each scope resolves to its own root."""
    with pytest.raises(ValueError):
        resolve_roots(global_=True, dest=tmp_path)

    assert resolve_roots(global_=False, dest=None) == [Path(".agents/skills")]
    assert resolve_roots(global_=True, dest=None) == [Path.home() / ".agents/skills"]
    assert resolve_roots(global_=False, dest=tmp_path / "x") == [(tmp_path / "x").resolve()]


def test_iter_skill_dirs_skips_hidden_and_dedupes(isolated_home, tmp_path):
    """Hidden entries and files are skipped; a symlink and its target count once."""
    root = tmp_path / "skills"
    skill = install_skill("content", root)
    (root / ".hidden").mkdir()
    (root / "a-file").write_text("x", encoding="utf-8")
    link_root = tmp_path / "link-root"
    link_root.mkdir()
    (link_root / SKILL_NAME).symlink_to(skill)

    assert iter_skill_dirs([root, link_root]) == [skill]


def test_installed_version_reads_the_stamp(isolated_home, tmp_path):
    """The version is read from the generated stamp; missing/unrelated files yield None."""
    skill_dir = install_skill("Generated with `agent-nook v1.2.3`", tmp_path / "skills")
    assert installed_version(skill_dir) == "1.2.3"
    assert installed_version(tmp_path) is None


def test_skill_hint_not_installed_fires_once_then_throttles(isolated_home, tmp_path, monkeypatch, capsys):
    """The not-installed hint prints once per 24 h (stamp file), then stays quiet."""
    monkeypatch.chdir(tmp_path)  # project root without .agents/skills

    _check_skill_hint()
    first = capsys.readouterr().err
    assert first.startswith("Hint: ")
    assert "skills add -g" in first

    _check_skill_hint()
    assert capsys.readouterr().err == ""


def test_skill_hint_suggests_update_for_stale_installs(isolated_home, tmp_path, monkeypatch, capsys):
    """A stale install triggers the update hint with the matching scope; a current one is silent."""
    from agent_nook import __version__

    monkeypatch.chdir(tmp_path)
    stamp = Path(tmp_path / "state" / "agent-nook" / "skill-hint.stamp")

    # Global stale install -> hint suggests `skills update -g`.
    global_dir = isolated_home / ".agents/skills" / SKILL_NAME
    global_dir.mkdir(parents=True)
    (global_dir / MANAGED_MARKER_FILENAME).touch()
    (global_dir / "SKILL.md").write_text("Generated with `agent-nook v0.0.1`", encoding="utf-8")
    _check_skill_hint()
    assert "skills update -g" in capsys.readouterr().err

    # Project-local stale install -> hint suggests `skills update` (no -g).
    stamp.unlink()
    shutil.rmtree(isolated_home / ".agents")
    local_dir = tmp_path / ".agents/skills" / SKILL_NAME
    local_dir.mkdir(parents=True)
    (local_dir / MANAGED_MARKER_FILENAME).touch()
    (local_dir / "SKILL.md").write_text("Generated with `agent-nook v0.0.1`", encoding="utf-8")
    _check_skill_hint()
    assert "skills update` to refresh" in capsys.readouterr().err

    # Up to date -> no hint at all.
    stamp.unlink()
    (local_dir / "SKILL.md").write_text(f"Generated with `agent-nook v{__version__}`", encoding="utf-8")
    _check_skill_hint()
    assert capsys.readouterr().err == ""


def test_skill_hint_suppressed_by_env_and_prerelease_versions(isolated_home, tmp_path, monkeypatch, capsys):
    """AGENT_NOOK_DISABLE_SKILL_HINT and rc/dev versions suppress the hint entirely."""
    monkeypatch.chdir(tmp_path)

    monkeypatch.setenv("AGENT_NOOK_DISABLE_SKILL_HINT", "1")
    _check_skill_hint()
    assert capsys.readouterr().err == ""

    monkeypatch.delenv("AGENT_NOOK_DISABLE_SKILL_HINT")
    monkeypatch.setattr("agent_nook.__version__", "1.0.0rc1")
    _check_skill_hint()
    assert capsys.readouterr().err == ""


def test_known_skills_contains_only_the_shipped_skill():
    """The registry matches what `add`/`remove` accept and what the package ships."""
    assert KNOWN_SKILLS == (SKILL_NAME,)
    assert SKILL_NAME == "agent-nook"