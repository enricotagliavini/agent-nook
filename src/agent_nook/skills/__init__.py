"""Agent skill for AI assistants: generation and management of the `agent-nook` skill.

The skill (``SKILL.md``) teaches AI agents how to use and configure agent-nook.
It is generated from the bundled template plus a command reference walked from
the CLI's argparse tree, so it always matches the installed version.

Modules:
    generator: render the SKILL.md content (``build_skill_md``).
    manager:   install / update / list / remove the skill, plus the startup hint.

Usage:
    from agent_nook.skills import build_skill_md, install_skill

    content = build_skill_md()
    install_skill(content, Path("~/.agents/skills"), force=False)
"""

from agent_nook.skills.generator import build_command_reference
from agent_nook.skills.generator import build_skill_md
from agent_nook.skills.manager import KNOWN_SKILLS
from agent_nook.skills.manager import MANAGED_MARKER_FILENAME
from agent_nook.skills.manager import SKILL_NAME
from agent_nook.skills.manager import RemoveResult
from agent_nook.skills.manager import SkillUpdateInfo
from agent_nook.skills.manager import agents_skills_global
from agent_nook.skills.manager import agents_skills_local
from agent_nook.skills.manager import check_skill_hint
from agent_nook.skills.manager import claude_root
from agent_nook.skills.manager import claude_skills_global
from agent_nook.skills.manager import claude_skills_local
from agent_nook.skills.manager import create_claude_symlink
from agent_nook.skills.manager import install_skill
from agent_nook.skills.manager import installed_version
from agent_nook.skills.manager import is_managed
from agent_nook.skills.manager import iter_skill_dirs
from agent_nook.skills.manager import remove_skills_in_root
from agent_nook.skills.manager import resolve_roots
from agent_nook.skills.manager import resolve_update_roots
from agent_nook.skills.manager import update_skills


__all__ = [
    "KNOWN_SKILLS",
    "MANAGED_MARKER_FILENAME",
    "SKILL_NAME",
    "RemoveResult",
    "SkillUpdateInfo",
    "agents_skills_global",
    "agents_skills_local",
    "build_command_reference",
    "build_skill_md",
    "check_skill_hint",
    "claude_root",
    "claude_skills_global",
    "claude_skills_local",
    "create_claude_symlink",
    "install_skill",
    "installed_version",
    "is_managed",
    "iter_skill_dirs",
    "remove_skills_in_root",
    "resolve_roots",
    "resolve_update_roots",
    "update_skills",
]
