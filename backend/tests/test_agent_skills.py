"""The skills for agents are kept twice, and both folders must hold the same.

Claude Code reads them only from `.claude/skills`, Codex only from `.agents/skills`. Links do not
work in every Windows checkout, so both hold real files (docs/agents/skills.md).
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
MASTER = ROOT / ".agents" / "skills"
COPY = ROOT / ".claude" / "skills"


def contents(folder: Path) -> dict[str, bytes]:
    files = (path for path in folder.rglob("*") if path.is_file())
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in files}


@pytest.mark.skipif(
    not MASTER.exists() and not COPY.exists(), reason="a source package has no skills"
)
def test_both_skill_folders_hold_the_same():
    master, copy = contents(MASTER), contents(COPY)
    different = sorted(
        name for name in master.keys() | copy.keys() if master.get(name) != copy.get(name)
    )
    assert not different, f"copy these from .agents/skills to .claude/skills: {different}"
